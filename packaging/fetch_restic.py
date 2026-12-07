"""Download the pinned restic into packaging/bin. Run from the repo root.

To upgrade, change the version and both hashes below (and the Dockerfile's).
The archive hash comes from
https://github.com/restic/restic/releases/download/v<version>/SHA256SUMS.
The release zip holds only the exe, so the license is fetched from the tag.
"""

import hashlib
import io
import urllib.request
import zipfile
from pathlib import Path

VERSION = "0.20.0"
SHA256 = "bba9061c3dce081701ab353ec8cb73a78be73b71a538aad560f2d1067602b7fe"
LICENSE_SHA256 = "6f08a01a9fab5b24e139a09f15cc24a73087c7bc09e3bacf099fdf2d767bf897"

archive = f"restic_{VERSION}_windows_amd64"
url = f"https://github.com/restic/restic/releases/download/v{VERSION}/{archive}.zip"
license_url = f"https://raw.githubusercontent.com/restic/restic/v{VERSION}/LICENSE"
output = Path("packaging/bin")


def download(address, expected):
    request = urllib.request.Request(address, headers={"User-Agent": "rclone-gui-build"})
    with urllib.request.urlopen(request) as response:
        data = response.read()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise SystemExit(f"Checksum mismatch for {address}: got {actual}, expected {expected}")
    return data


data = download(url, SHA256)
license_text = download(license_url, LICENSE_SHA256)

output.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(io.BytesIO(data)) as zip_file:
    (output / "restic.exe").write_bytes(zip_file.read(f"{archive}.exe"))
# restic's BSD license, which must ship with the binary.
(output / "restic-LICENSE.txt").write_bytes(license_text)
print(f"restic {VERSION} written to {output}")
