"""Verify or regenerate the offline DoH allowlist from the pinned Public Suffix List."""

import argparse
import hashlib
from pathlib import Path

PSL_SHA256 = "1e517643606d13f3eff2f0b10e76e2617a257784f0737cd1e75e11134b6b52c7"
OUTPUT = Path(__file__).resolve().parents[1] / "src/cvd/media/tlds.txt"

# Keep the existing privacy boundary. An entry in the PSL may precede delegation.
EXCLUDED = {
    "hotel",
    "onion",
    "xn--mgb2ddes",
    "xn--mgba3a4fra",
    "xn--mgbai9a5eva00b",
    "xn--mgberp4a5d4a87g",
    "xn--mgbqly7c0a67fbc",
    "xn--mgbqly7cvafr",
    "xn--mgbtf8fl",
    "xn--mix082f",
    "xn--nnx388a",
}


def generate(data: bytes) -> str:
    if hashlib.sha256(data).hexdigest() != PSL_SHA256:
        raise ValueError("This is not the reviewed Public Suffix List snapshot")
    source = data.decode("utf-8")
    icann = source.split("// ===BEGIN ICANN DOMAINS===", 1)[1]
    icann = icann.split("// ===END ICANN DOMAINS===", 1)[0]
    zones = {
        rule.rsplit(".", 1)[-1].encode("idna").decode("ascii").lower()
        for line in icann.splitlines()
        if (rule := line.partition("//")[0].strip())
    }
    if not zones >= EXCLUDED or len(zones - EXCLUDED) != 1435:
        raise ValueError("Unexpected change to the DoH allowlist")
    notice = " ".join(line.removeprefix("// ") for line in source.splitlines()[:3])
    header = f"# {notice} Modified ICANN section of Public Suffix List 2026-12-23."
    return "\n".join([header, *sorted(zones - EXCLUDED), ""])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--write", action="store_true", help="Update the packaged allowlist")
    args = parser.parse_args()
    result = generate(args.snapshot.read_bytes())
    if args.write:
        OUTPUT.write_text(result, encoding="ascii", newline="\n")
    elif OUTPUT.read_text(encoding="ascii") != result:
        raise SystemExit("Packaged allowlist differs from the reviewed snapshot")


if __name__ == "__main__":
    main()
