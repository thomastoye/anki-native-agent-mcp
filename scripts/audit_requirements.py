"""List installed versions for pip-audit, verifying the Nixpkgs orjson alias."""

import sys
from importlib.metadata import distributions


def main():
    packages = {dist.name.lower(): dist.version for dist in distributions()}
    if "meteorjson" in packages and "orjson" in packages:
        import meteorjson
        import orjson

        if orjson is meteorjson and orjson.dumps is meteorjson.dumps:
            print("Verified orjson alias, auditing meteorjson instead", file=sys.stderr)
            del packages["orjson"]
    for name, version in sorted(packages.items()):
        print(f"{name}=={version}")


if __name__ == "__main__":
    main()
