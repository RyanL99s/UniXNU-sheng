#!/usr/bin/env python3
import os, sys, json, time, urllib.request, urllib.error, zipfile, subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

REPO = os.environ.get("GITHUB_REPOSITORY", "RyanL99s/UniXNU-sheng")
TOKEN = os.environ["GH_TOKEN"]
ARTIFACT_ID = os.environ.get("ARTIFACT_ID", "18387247913")
EXPECTED_SIZE = int(os.environ.get("EXPECTED_SIZE", "14332537031"))
TAG = os.environ.get("TAG", "sheng-dual-512g-v1")

def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)

def get_sas_url():
    # Request redirect manually so we get Location header with SAS token
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}/actions/artifacts/{ARTIFACT_ID}/zip",
        headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json"},
    )
    try:
        r = opener.open(req, timeout=30)
        return r.geturl()
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 307, 308):
            return e.headers["Location"]
        raise

sas_url = get_sas_url()
log(f"Got SAS URL (length {len(sas_url)})")

# Verify size via HEAD or small range
req = urllib.request.Request(sas_url, headers={"Range": "bytes=0-0"})
with urllib.request.urlopen(req, timeout=30) as r:
    cr = r.headers.get("Content-Range", "")
    log(f"Range probe status {r.status}, Content-Range: {cr}")
    total_size = EXPECTED_SIZE
    if "/" in cr:
        total_size = int(cr.split("/")[-1])
        assert total_size == EXPECTED_SIZE, f"Size mismatch: {total_size} != {EXPECTED_SIZE}"

out_zip = "artifact.zip"
fd = os.open(out_zip, os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o644)
os.ftruncate(fd, total_size)

CHUNK = 64 * 1024 * 1024  # 64 MiB
ranges = []
for s in range(0, total_size, CHUNK):
    e = min(total_size, s + CHUNK) - 1
    ranges.append((s, e))

log(f"Downloading {total_size/1e9:.2f} GB in {len(ranges)} chunks of {CHUNK//(1024*1024)} MiB with 16 workers...")

def fetch_chunk(idx_se):
    idx, (s, e) = idx_se
    for attempt in range(1, 9):
        try:
            rq = urllib.request.Request(sas_url, headers={"Range": f"bytes={s}-{e}"})
            with urllib.request.urlopen(rq, timeout=25) as resp:
                data = resp.read()
            if len(data) != (e - s + 1):
                raise IOError(f"short read {len(data)} != {e-s+1}")
            os.pwrite(fd, data, s)
            return e - s + 1
        except Exception as ex:
            log(f"Chunk {idx} attempt {attempt} failed: {ex}; retrying...")
            time.sleep(min(10, attempt * 2))
    raise RuntimeError(f"Chunk {idx} failed after 8 attempts")

done_bytes = 0
done_chunks = 0
t0 = time.time()
with ThreadPoolExecutor(max_workers=16) as ex:
    futs = [ex.submit(fetch_chunk, (i, se)) for i, se in enumerate(ranges)]
    for fut in as_completed(futs):
        n = fut.result()
        done_bytes += n
        done_chunks += 1
        if done_chunks % 16 == 0 or done_chunks == len(ranges):
            el = time.time() - t0
            log(f"Progress: {done_bytes/1e9:.2f}/{total_size/1e9:.2f} GB ({done_chunks}/{len(ranges)} chunks) in {el:.0f}s ({done_bytes/el/1e6:.1f} MB/s)")

os.fsync(fd)
os.close(fd)
log("Artifact zip fully downloaded! Verifying and extracting...")

with zipfile.ZipFile(out_zip, "r") as zf:
    log("Zip entries: " + ", ".join(zf.namelist()))
    zf.extractall("bundle")
os.remove(out_zip)
log("Extracted to bundle/:")
subprocess.run(["ls", "-lhR", "bundle"], check=True)

# Create or get release
out = subprocess.run(
    ["gh", "api", f"repos/{REPO}/releases/tags/{TAG}"],
    capture_output=True, text=True, env={**os.environ}
)
if out.returncode == 0:
    rel = json.loads(out.stdout)
else:
    res = subprocess.run(
        ["gh", "api", "-X", "POST", f"repos/{REPO}/releases", "-f", f"tag_name={TAG}",
         "-f", "name=sheng macOS dual 512GiB (UniXNU v1.1.2)",
         "-f", "body=16GB RAM variant, 512 GiB unixnu partition, UniXNU v1.1.2 (macOS 27.3)."],
        capture_output=True, text=True, check=True, env={**os.environ}
    )
    rel = json.loads(res.stdout)
rel_id = rel["id"]
log(f"Target release id={rel_id}")

# List existing assets so we can skip/delete duplicates
def list_assets():
    r = subprocess.run(["gh", "api", f"repos/{REPO}/releases/{rel_id}/assets?per_page=100"], capture_output=True, text=True, check=True)
    return {a["name"]: a["id"] for a in json.loads(r.stdout)}

existing = list_assets()

def upload_file(filepath, remote_name):
    # Delete existing asset with same name if present
    cur = list_assets()
    if remote_name in cur:
        subprocess.run(["gh", "api", "-X", "DELETE", f"repos/{REPO}/releases/assets/{cur[remote_name]}"], capture_output=True)
    url = f"https://uploads.github.com/repos/{REPO}/releases/{rel_id}/assets?name={remote_name}"
    log(f"START upload {remote_name} ({os.path.getsize(filepath)/1e6:.1f} MB)")
    t1 = time.time()
    subprocess.run([
        "curl", "-fsSL", "--retry", "4", "--retry-all-errors", "--connect-timeout", "20", "--max-time", "1800",
        "-X", "POST", "-H", f"Authorization: Bearer {TOKEN}",
        "-H", "Content-Type: application/octet-stream",
        "--data-binary", f"@{filepath}", url
    ], check=True)
    el = time.time() - t1
    log(f"DONE upload {remote_name} in {el:.0f}s ({os.path.getsize(filepath)/1e6/el:.1f} MB/s)")

# 1) Boot image FIRST (fast! ~100-200 MB)
boot_local = "bundle/boot_b_image/boot-16gb.img"
upload_file(boot_local, "boot-16gb.img")
log("BOOT IMAGE IS LIVE ON RELEASE!")

# 2) SHA256SUMS and root parts in parallel (4 workers)
other_files = []
if os.path.isfile("bundle/SHA256SUMS.txt"):
    other_files.append(("bundle/SHA256SUMS.txt", "SHA256SUMS.txt"))
import glob
parts = sorted(glob.glob("bundle/unixnu-root.tar.gz.part*"))
for p in parts:
    other_files.append((p, os.path.basename(p)))

with ThreadPoolExecutor(max_workers=4) as ex:
    futs = [ex.submit(upload_file, fp, rn) for fp, rn in other_files]
    for f in as_completed(futs):
        f.result()

log("ALL ASSETS UPLOADED SUCCESSFULLY!")
subprocess.run(["gh", "release", "view", TAG, "--repo", REPO], check=True)
