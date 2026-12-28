#!/usr/bin/env python3
"""Re-post a review for a given PR using existing run directories.
Usage: repost.py <run-dir> [<run-dir> ...]
"""
import sys, json, re
sys.path.insert(0, '/root/openwatch/auto')
import server
runs = sys.argv[1:]
if not runs:
    sys.exit('usage: repost.py <run-dir> [<run-dir> ...]')
results = [json.load(open(r + '/result.json')) for r in runs]
pr_url = results[0]['pr']['url']
diff = server.changed_lines(pr_url)
payload = server.build_review(results, diff)
m = re.match(r'https://github\.com/([^/]+/[^/]+)/pull/(\d+)', pr_url)
server.post_review(m.group(1), int(m.group(2)), payload)
print(f'posted on {pr_url}: {len(payload["comments"])} inline')
