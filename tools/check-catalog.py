#!/usr/bin/env python3
"""Check that every image named in the app catalog exists in its registry."""
import concurrent.futures
import pathlib
import re
import sys
import urllib.error
import urllib.request

ACCEPT = ", ".join(f"application/vnd.{t}" for t in (
    "oci.image.index.v1+json", "docker.distribution.manifest.list.v2+json",
    "docker.distribution.manifest.v2+json", "oci.image.manifest.v1+json"))


def check(image):
    name, tag = image.rsplit(":", 1)
    first = name.split("/")[0]
    if "." in first:
        host, path = name.split("/", 1)
    else:
        host, path = "registry-1.docker.io", name if "/" in name else f"library/{name}"
    url, headers = f"https://{host}/v2/{path}/manifests/{tag}", {"Accept": ACCEPT}
    for _ in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers, method="HEAD"), timeout=20) as r:
                return r.status == 200, "ok"
        except urllib.error.HTTPError as err:
            ask = dict(re.findall(r'(\w+)="([^"]*)"', err.headers.get("WWW-Authenticate", "")))
            if err.code != 401 or "realm" not in ask:
                return False, f"HTTP {err.code}"
            query = f"{ask['realm']}?service={ask.get('service', '')}&scope=repository:{path}:pull"
            with urllib.request.urlopen(query, timeout=20) as r:
                import json
                data = json.load(r)
            headers["Authorization"] = "Bearer " + (data.get("token") or data["access_token"])
        except OSError as err:
            return False, str(err)
    return False, "not allowed"


images = sorted({m for f in pathlib.Path(__file__).parent.parent.glob("catalog/*/compose.yaml")
                 for m in re.findall(r"^\s+image:\s*(\S+)", f.read_text(), re.M)})
with concurrent.futures.ThreadPoolExecutor(8) as pool:
    results = list(zip(images, pool.map(check, images)))
for image, (good, why) in results:
    print("ok  " if good else "FAIL", image, "" if good else why)
sys.exit(not all(good for _, (good, _) in results))
