#!/usr/bin/env python3
"""Download a model from eval/ci_models.json at its pinned revision; write provenance.

Usage: fetch_model.py <model-id> <models-dir>
Files land in <models-dir>/<model-id>/. Only files whose download completed are
reused (partial downloads stay as .part and are resumed). provenance.json records repo, revision, file, size and sha256 of what was served.
"""
import hashlib
import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    model_id, base = sys.argv[1], pathlib.Path(sys.argv[2])
    spec = json.loads((ROOT / "eval/ci_models.json").read_text())["models"][model_id]
    out = base / model_id
    out.mkdir(parents=True, exist_ok=True)
    prov = []
    for f in spec["files"]:
        dest = out / f["file"]
        url = f"https://huggingface.co/{f['repo']}/resolve/{f['rev']}/{f['file']}"
        done = dest.with_name(dest.name + ".complete")
        ident = f"{f['repo']}@{f['rev']}/{f['file']}"
        if dest.exists() and (not done.exists() or done.read_text().strip() != ident):
            # A final file is reused only if its completion marker names this exact repo, revision
            # and file; otherwise (no marker, or an older pin) it is fetched again.
            dest.unlink()
            done.unlink(missing_ok=True)

        if not dest.exists():
            # Download to .part and publish only after curl succeeds, so a cached or interrupted
            # partial file is resumed (-C -), never mistaken for a complete one.
            # The partial file is named after the requested identity, so a partial of another pin is
            # never resumed into this one; stale partials of other pins are removed.
            part = dest.with_name(f"{dest.name}.{hashlib.sha256(ident.encode()).hexdigest()[:12]}.part")
            for stale in out.glob(dest.name + ".*part"):
                if stale != part:
                    stale.unlink()
            print("downloading", url, flush=True)
            subprocess.run(["curl", "-fL", "--retry", "10", "--retry-delay", "5", "--retry-all-errors",
                            "-C", "-", "-o", str(part), url], check=True)
            part.rename(dest)
            done.write_text(ident + "\n")
        prov.append({**f, "bytes": dest.stat().st_size, "sha256": sha256(dest)})
    (out / "provenance.json").write_text(json.dumps({"model": model_id, "files": prov}, indent=2))
    print(json.dumps(prov, indent=2))


if __name__ == "__main__":
    main()
