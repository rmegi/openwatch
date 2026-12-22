"""Stand-in for the gh CLI. Answers come from the JSON file named by FAKE_GH_DATA:
{"pr": {...gh pr view fields...}, "api": {"<api path>": [...items...]}}"""

import json
import os
import sys

args = sys.argv[1:]
data = json.load(open(os.environ["FAKE_GH_DATA"])) if os.environ.get("FAKE_GH_DATA") else {}

if args[:1] == ["--version"]:
    print("gh version 0.0.0-fake")
elif args[:2] == ["auth", "status"]:
    print("Logged in to github.com", file=sys.stderr)
elif args[:2] == ["auth", "git-credential"]:
    pass
elif args[:2] == ["repo", "view"]:
    if args[2] not in data.get("readable_repos", []):
        print(f"GraphQL: Could not resolve to a Repository with the name '{args[2]}'.", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"nameWithOwner": args[2]}))
elif args[:2] == ["pr", "view"]:
    print(json.dumps(data["pr"]))
elif args[:1] == ["api"]:
    path = args[-1]
    if path not in data.get("api", {}):
        print(f"gh: Not Found (HTTP 404) {path}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps([data["api"][path]]))  # --slurp wraps pages in a list
else:
    print(f"fake gh: unsupported {args}", file=sys.stderr)
    sys.exit(2)
