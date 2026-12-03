#!/usr/bin/env python3
"""Attach ISM policies on OpenSearch to indices migrated from Elasticsearch 7.x or 8.x.

Elasticsearch records each index's ILM policy in its index settings. Migrating the indices
to OpenSearch, by snapshot restore or by reindexing, does not turn those into ISM policy
assignments, so this script:

  1. Reads index.lifecycle.name, index.lifecycle.rollover_alias and
     index.lifecycle.indexing_complete for every index on the Elasticsearch source.
  2. Maps each ILM policy name to an ISM policy ID (same name unless --policy-map says otherwise).
  3. For each of those indices that exists on the OpenSearch target and is not already managed:
       - removes archived.* settings left by a snapshot restore, which block settings updates
         (the index is closed and reopened, so run it before applications use the index;
         a data stream write index cannot be closed, so its archived settings are kept)
       - sets plugins.index_state_management.rollover_alias when the source had a rollover alias
       - sets plugins.index_state_management.rollover_skip on indices that already rolled over
         on the source or are not the write index for their alias on the target
       - attaches the ISM policy with POST _plugins/_ism/add/<index>

The ISM policies must already exist on the target. Run with --dry-run first.

Usage:
  python avn-apply-elastic-policies.py --config config.json --dry-run
  python avn-apply-elastic-policies.py --config config.json [--policy-map map.json] [--indices 'audit-*']

config.json:
  {
    "source": {"host": "my-deployment.es.us-central1.gcp.cloud.es.io", "port": 443,
               "user": "elastic", "password": "<password>"},
    "target": {"host": "my-service-myproject.aivencloud.com", "port": 12345,
               "user": "avnadmin", "password": "<password>"}
  }
Each section takes "host" and "port" (HTTPS), or a full "url" instead. For authentication, use
"user" and "password", or an Elasticsearch "api_key" (base64 id:key) for the source.
TLS certificates are verified; add "ca_file" for a private CA, or "verify": false to skip the check.

map.json (optional), ILM policy name -> ISM policy ID:
  {"audit-rollover": "audit-rollover-ism"}
"""

import argparse
import json
import sys
from fnmatch import fnmatch
from urllib.parse import quote

import requests
import urllib3

ILM_NAME = "index.lifecycle.name"
ILM_ALIAS = "index.lifecycle.rollover_alias"
ILM_COMPLETE = "index.lifecycle.indexing_complete"
ISM_ALIAS = "plugins.index_state_management.rollover_alias"
ISM_SKIP = "plugins.index_state_management.rollover_skip"


class Cluster:
    def __init__(self, name, cfg):
        self.name = name
        if cfg.get("url"):
            self.url = cfg["url"].rstrip("/")
        else:
            self.url = f"https://{cfg['host']}:{cfg['port']}"
        self.session = requests.Session()
        if cfg.get("api_key"):
            self.session.headers["Authorization"] = f"ApiKey {cfg['api_key']}"
        elif cfg.get("user"):
            self.session.auth = (cfg["user"], cfg["password"])
        if cfg.get("ca_file"):
            self.session.verify = cfg["ca_file"]
        elif cfg.get("verify") is False:
            self.session.verify = False
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        self.session.headers["Content-Type"] = "application/json"

    def request(self, method, path, body=None, ok=(200,)):
        try:
            resp = self.session.request(method, f"{self.url}{path}",
                                        data=json.dumps(body) if body is not None else None,
                                        timeout=60)
        except requests.exceptions.SSLError as e:
            raise SystemExit(f"ERROR: TLS check failed for {self.name} {self.url}. "
                             f"Add \"ca_file\" or \"verify\": false to its config section. ({e})")
        except requests.exceptions.ConnectionError as e:
            raise SystemExit(f"ERROR: cannot connect to {self.name} {self.url} ({e})")
        if resp.status_code not in ok:
            raise RuntimeError(f"{self.name} {method} {path} -> {resp.status_code}: {resp.text[:500]}")
        return resp.json() if resp.text else {}


def is_user_index(index):
    # Skip system and hidden indices, and Elasticsearch's own ILM and SLM history indices
    # (plain indices before 7.9, data streams after), but keep the backing indices of user data streams.
    if index.startswith(".ds-"):
        return not index.startswith((".ds-.", ".ds-ilm-history", ".ds-slm-history"))
    return not index.startswith((".", "ilm-history-", "slm-history-"))


def read_source_assignments(source, patterns):
    path = "/_all/_settings/" + ",".join([ILM_NAME, ILM_ALIAS, ILM_COMPLETE]) + "?flat_settings=true"
    try:
        settings = source.request("GET", path + "&expand_wildcards=open,closed,hidden")
    except RuntimeError:
        # Elasticsearch before 7.7 does not accept expand_wildcards=hidden.
        settings = source.request("GET", path + "&expand_wildcards=open,closed")
    assignments = {}
    for index, body in settings.items():
        s = body.get("settings", {})
        policy = s.get(ILM_NAME)
        if not policy or not is_user_index(index):
            continue
        if patterns and not any(fnmatch(index, p) for p in patterns):
            continue
        assignments[index] = {
            "policy": policy,
            "alias": s.get(ILM_ALIAS),
            "indexing_complete": str(s.get(ILM_COMPLETE, "false")).lower() == "true",
        }
    return assignments


def target_indices(target):
    rows = target.request("GET", "/_cat/indices?format=json&h=index&expand_wildcards=all")
    return {row["index"] for row in rows}


def write_indices_by_alias(target, aliases):
    result = {}
    for alias in aliases:
        body = target.request("GET", f"/_alias/{quote(alias)}", ok=(200, 404))
        writers = [i for i, b in body.items()
                   if isinstance(b, dict) and b.get("aliases", {}).get(alias, {}).get("is_write_index")]
        if not writers:
            # An alias on a single index is its write index even without is_write_index.
            members = [i for i, b in body.items() if isinstance(b, dict) and alias in b.get("aliases", {})]
            writers = members if len(members) == 1 else []
        result[alias] = set(writers)
    return result


def managed_policy(target, index):
    info = target.request("GET", f"/_plugins/_ism/explain/{quote(index)}").get(index, {})
    return (info.get("index.plugins.index_state_management.policy_id")
            or info.get("index.opendistro.index_state_management.policy_id")
            or info.get("policy_id"))


def archived_settings(target, index):
    settings = target.request("GET", f"/{quote(index)}/_settings?flat_settings=true")
    return sorted(k for k in settings.get(index, {}).get("settings", {}) if k.startswith("archived."))


def clear_archived_settings(target, index):
    """Remove archived.* settings, which block every settings update on the index.

    A restored Elasticsearch index carries its ILM settings as archived.index.lifecycle.*.
    Archived settings can only be removed while the index is closed, so the index is closed
    briefly and reopened.
    """
    archived = archived_settings(target, index)
    if not archived:
        return
    print(f"      {index}: removing {', '.join(archived)} (closes and reopens the index)")
    target.request("POST", f"/{quote(index)}/_close")
    try:
        target.request("PUT", f"/{quote(index)}/_settings", {"archived.*": None})
    finally:
        target.request("POST", f"/{quote(index)}/_open")


def data_stream_write_indices(target):
    # The last backing index of a data stream is its write index, which cannot be closed.
    body = target.request("GET", "/_data_stream", ok=(200, 404))
    return {ds["indices"][-1]["index_name"] for ds in body.get("data_streams", []) if ds.get("indices")}


def existing_ism_policies(target):
    body = target.request("GET", "/_plugins/_ism/policies?size=1000")
    return {p["_id"] for p in body.get("policies", [])}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True, help="JSON file with source and target connection details")
    parser.add_argument("--policy-map", help="JSON file mapping ILM policy names to ISM policy IDs")
    parser.add_argument("--indices", nargs="*", default=[], help="Only process indices matching these patterns")
    parser.add_argument("--dry-run", action="store_true", help="Print what would change without changing anything")
    args = parser.parse_args()

    with open(args.config) as f:
        cfg = json.load(f)
    policy_map = {}
    if args.policy_map:
        with open(args.policy_map) as f:
            policy_map = json.load(f)

    source = Cluster("source", cfg["source"])
    target = Cluster("target", cfg["target"])

    assignments = read_source_assignments(source, args.indices)
    print(f"Found {len(assignments)} indices with an ILM policy on the source.")
    if not assignments:
        return 0

    on_target = target_indices(target)
    ism_policies = existing_ism_policies(target)
    writers = write_indices_by_alias(target, {a["alias"] for a in assignments.values() if a["alias"]})
    ds_writers = data_stream_write_indices(target)

    counts = {"attached": 0, "already_managed": 0, "missing_index": 0, "missing_policy": 0, "failed": 0}
    for index in sorted(assignments):
        a = assignments[index]
        ism_id = policy_map.get(a["policy"], a["policy"])
        if index not in on_target:
            print(f"SKIP  {index}: not on target")
            counts["missing_index"] += 1
            continue
        if ism_id not in ism_policies:
            print(f"SKIP  {index}: ISM policy '{ism_id}' (from ILM '{a['policy']}') does not exist on target")
            counts["missing_policy"] += 1
            continue
        try:
            current = managed_policy(target, index)
            if current:
                print(f"SKIP  {index}: already managed by '{current}'")
                counts["already_managed"] += 1
                continue

            new_settings = {}
            if a["alias"]:
                new_settings[ISM_ALIAS] = a["alias"]
                if a["indexing_complete"] or index not in writers.get(a["alias"], set()):
                    new_settings[ISM_SKIP] = True

            note = f" settings={new_settings}" if new_settings else ""
            print(f"{'PLAN' if args.dry_run else 'APPLY'} {index}: policy '{ism_id}'{note}")
            archived = archived_settings(target, index)
            if archived and index in ds_writers:
                # Attaching the policy does not need the archived settings removed, only settings updates do.
                print(f"WARN  {index}: keeping {', '.join(archived)} because a data stream write index cannot "
                      f"be closed. Settings updates on it fail until they are removed after the next rollover.")
                archived = []
            if args.dry_run:
                if archived:
                    print(f"      {index}: would remove {', '.join(archived)} (closes and reopens the index)")
                counts["attached"] += 1
                continue

            if archived:
                clear_archived_settings(target, index)
            if new_settings:
                target.request("PUT", f"/{quote(index)}/_settings",
                               {f"index.{k}": v for k, v in new_settings.items()})
            result = target.request("POST", f"/_plugins/_ism/add/{quote(index)}", {"policy_id": ism_id})
            if result.get("failures"):
                reasons = [f.get("reason", "") for f in result.get("failed_indices", [])]
                # ISM explain lags _ism/add by about a second, so a policy attached moments ago
                # (e.g. by a previous run) shows up here rather than in managed_policy().
                if reasons and all("already has a policy" in r for r in reasons):
                    print(f"SKIP  {index}: already managed")
                    counts["already_managed"] += 1
                    continue
                raise RuntimeError(json.dumps(result.get("failed_indices")))
            counts["attached"] += 1
        except RuntimeError as e:
            print(f"FAIL  {index}: {e}")
            counts["failed"] += 1

    label = "would attach" if args.dry_run else "attached"
    print(f"\nSummary: {label} {counts['attached']}, already managed {counts['already_managed']}, "
          f"not on target {counts['missing_index']}, missing ISM policy {counts['missing_policy']}, "
          f"failed {counts['failed']}")
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, ValueError, KeyError) as e:
        # Connection, authentication and config problems: report them without a traceback.
        sys.exit(f"ERROR: missing config key {e}" if isinstance(e, KeyError) else f"ERROR: {e}")
