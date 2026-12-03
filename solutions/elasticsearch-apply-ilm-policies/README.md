# Apply Elasticsearch ILM policies to indices migrated to Aiven for OpenSearch

Elasticsearch 7.x and 8.x record each index's ILM policy in its index settings
(`index.lifecycle.name`). Migrating the indices to OpenSearch does not turn those into ISM
policy assignments, so the migrated indices are not managed by any policy. After a snapshot
restore, the ILM settings are kept only as `archived.index.lifecycle.*`.

This script reads the ILM assignments from the Elasticsearch source and attaches the
matching ISM policies to the same indices on Aiven for OpenSearch. It works after a snapshot
restore and after a reindex-style migration, as long as the indices keep their names.

## Prerequisites

Before running the script, ensure the following:

- A machine with network access to both the Elasticsearch source and Aiven for OpenSearch
- Python 3 with the `requests` package (`pip install -r requirements.txt`)
- All the indices have been migrated to the target
- The ISM policies already exist on the target. The script attaches policies, it does
  not convert ILM policy definitions to ISM

### Snapshot compatibility

Not every Elasticsearch snapshot can be restored into OpenSearch. In local tests with the
upstream open source container images, only the Elasticsearch 7.10 snapshot restored, and
only into OpenSearch 2.x:

| Snapshot from | OpenSearch 2.19 | OpenSearch 3.6 |
|---|---|---|
| Elasticsearch 7.10.2 | restores | `Unsupported version [ES 7.10.2]` |
| Elasticsearch 7.17.29 | repository unreadable (`unknown field [uuid]`) | repository unreadable |
| Elasticsearch 8.19.26 | repository unreadable (`unknown field [uuid]`) | repository unreadable |

The Elasticsearch 7.10.2 snapshot also restored into Aiven for OpenSearch 2.19 from a Google
Cloud Storage custom repository.

For newer Elasticsearch versions, migrate the data another way (for example by reindexing)
and then run this script, which reads ILM assignments from Elasticsearch 7.x and 8.x.

### Restoring on Aiven for OpenSearch

On Aiven for OpenSearch, the `_snapshot` API is not available directly. Add the repository as a
[custom repository](https://aiven.io/docs/products/opensearch/howto/migrate-external-snapshots-aiven-opensearch)
and restore with the Aiven CLI. The restore accepts `indices`, `include_aliases`,
`ignore_unavailable`, `rename_pattern` and `rename_replacement`:

```bash
avn service opensearch snapshot restore --project PROJECT SERVICE REPOSITORY SNAPSHOT \
  '{"indices": "logs-*,*my-stream*", "include_aliases": true}'
```

### Data streams

Restore data streams with a wildcard pattern, for example `"indices": "*my-stream*"`.
OpenSearch 2.19 rejects the exact data stream name with `no such index`, but restores the
data stream and its backing indices when they match a wildcard.

### Set up the target for future rollovers

The script handles the indices that exist at migration time. Elasticsearch index templates
are not migrated, and they would carry ILM settings that OpenSearch does not use. So for
lifecycle management to continue on the indices that ISM creates later:

- Add an `ism_template` to each ISM policy that should apply to new indices, for example
  `"ism_template": [{"index_patterns": ["logs-*"], "priority": 100}]`.
  New indices created by rollover then get the policy automatically
- For alias-based rollover, create an index template that sets
  `plugins.index_state_management.rollover_alias` for the new indices
- For data streams, create an index template with `"data_stream": {}` that matches the data
  stream. Without it, ISM rollover fails with `no matching index template found for data stream`

## What the script does

For every user index on the source that has an ILM policy, and that exists on the target
and is not already managed by ISM, the script:

1. Maps the ILM policy name to an ISM policy ID (the same name, unless a policy map says otherwise)
2. Removes `archived.*` settings left by a snapshot restore, because they make settings
   updates on the index fail with `unknown setting [archived...]`. Archived settings can only
   be removed from a closed index, so **the index is closed and reopened**. Run the script
   before applications use the indices
3. Sets `plugins.index_state_management.rollover_alias` when the source had a rollover alias
4. Sets `plugins.index_state_management.rollover_skip` on indices that already rolled over
   on the source, or that are not the write index for their alias on the target
5. Attaches the ISM policy with `POST _plugins/_ism/add/<index>`

System and hidden indices are skipped, as are Elasticsearch's own ILM and SLM history
indices. Backing indices of user data streams are processed.

The write index of a data stream cannot be closed, so the script keeps its archived settings
and prints a `WARN` line. The policy is still attached and rollover works, but ISM actions
that change index settings fail on that index. After the next rollover it is no longer the
write index, and you can remove the archived settings yourself:

```bash
curl -X POST "$SERVICE_URL/<index>/_close"
curl -X PUT "$SERVICE_URL/<index>/_settings" -H 'Content-Type: application/json' -d '{"archived.*": null}'
curl -X POST "$SERVICE_URL/<index>/_open"
```

## Running the script

### Create the configuration file

Create a JSON configuration file with the connection details for the source
(Elasticsearch) and target (Aiven for OpenSearch) services. See `sample.conf`:

```json
{
    "source": {
        "host": "my-deployment.es.us-central1.gcp.cloud.es.io",
        "port": 443,
        "user": "elastic",
        "password": "<password>"
    },
    "target": {
        "host": "test-os.avns.net",
        "port": 12345,
        "user": "avnadmin",
        "password": "<password>"
    }
}
```

Each section takes `host` and `port` (HTTPS), or a full `url` instead. For authentication,
use `user` and `password`, or an Elasticsearch `api_key` (base64 `id:key`) for the source.
TLS certificates are verified. Add `ca_file` for a private CA, or `"verify": false` to skip
the check.

### Optional: map ILM policy names to ISM policy IDs

If the ISM policies on the target have different names from the ILM policies on the
source, create a JSON file that maps one to the other:

```json
{"audit-rollover": "audit-rollover-ism"}
```

### Do a dry run

Print what would change without changing anything, including which indices would be
closed and reopened:

```bash
python avn-apply-elastic-policies.py --config config.json --dry-run
```

### Apply the policies

```bash
python avn-apply-elastic-policies.py --config config.json [--policy-map map.json] [--indices 'audit-*']
```

`--indices` limits the run to indices matching one or more patterns.

The script prints a summary of how many policies were attached and how many indices were
skipped because they were already managed, missing on the target, or mapped to an ISM
policy that does not exist. It exits with a non-zero status if any index failed.

### Re-running the script

Indices that are already managed by an ISM policy are skipped, so the script can be run
again, for example after creating a missing ISM policy.

### Monitor ISM

Check that the policies initialized and that no index is in a failed state:

```bash
curl "$SERVICE_URL/_plugins/_ism/explain?pretty"
```
