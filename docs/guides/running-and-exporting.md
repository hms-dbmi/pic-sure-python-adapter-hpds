# Running Queries & Exporting Data

This guide covers executing queries and saving results.

## Running Queries

Use `session.runQuery()` with your query and a result type:

### Count

Get the number of matching participants:

```python
count_result = session.runQuery(my_query, type="count")
if count_result.value is not None:
    print(f"{count_result.value} participants match")
else:
    print(f"fewer than {count_result.cap} participants match (suppressed)")
```

Returns a `CountResult`. Access the numeric count via `.value` (which may be
`None` on open-access deployments that suppress small counts — check `.cap`
in that case).

### Participant Data

Get participant-level data as a DataFrame:

```python
df = session.runQuery(my_query, type="participant")
df.head()
```

Returns a pandas DataFrame with one row per participant. The global
variables `\\_consents\\`, `\\_source_subject_id\\` and
`\\_source_sample_id\\` come before the query's own columns; timestamp
results and PFB exports carry them too.

### Time Series Data

Get time-series data as a DataFrame:

```python
df = session.runQuery(my_query, type="timestamp")
df.head()
```

Returns a pandas DataFrame with repeated measurements over time.

Participant and timestamp results are built by a job on the server: the
adapter submits the query, polls until the server reports the result
ready, then downloads it. The submit and the wait together are bounded
by the request timeout you pass to `connect(timeout=...)`, ten minutes
by default, and a status check that is throttled, answered with a 5xx
or lost to a network failure is tried again inside that budget. The
download that follows sits outside it and carries the same value as its
own deadline, so a call can run somewhat past the timeout end to end. A
query that is still running when the budget passes raises
`PicSureConnectionError` naming the query id and the budget; a query the
server fails raises `PicSureQueryError`. Raise the timeout for a cohort
that takes longer to assemble.

### Variant Result Types

Queries with genomic filters also support four variant-specific result types:

| Type | Returns |
|---|---|
| `variant_count` | `CountResult` - count of matching variants |
| `variant_list` | `list[str]` - list of matching variant identifiers |
| `vcf_excerpt` | DataFrame - VCF-formatted excerpt of matching variants |
| `aggregate_vcf_excerpt` | DataFrame - aggregated VCF excerpt |

```python
variant_count = session.runQuery(genomic_query, type="variant_count")
variant_ids = session.runQuery(genomic_query, type="variant_list")
vcf_df = session.runQuery(genomic_query, type="vcf_excerpt")
```

!!! note
    These result types are not served by BDC primary environments yet. The adapter
    raises `PicSureQueryError` with a clear message on an empty or 5xx response.
    Genomic filters work normally with `count` and `participant` on all genomic-capable
    platforms.

## Exporting Data

### CSV

```python
df = session.runQuery(my_query, type="participant")
session.exportCSV(df, "my_cohort.csv")
```

### TSV

```python
session.exportTSV(df, "my_cohort.tsv")
```

### PFB

PFB export runs the query server-side and writes the result directly
to a file:

```python
session.exportAsPFB(my_query, "my_cohort.pfb")
```

!!! note
    Exporting needs no extra dependency. The server builds the PFB and
    the adapter streams its Avro bytes to disk. Opening the file
    afterwards is what needs a PFB reader, for example `fastavro`:
    ```python
    import pandas as pd
    from fastavro import reader

    with open("my_cohort.pfb", "rb") as handle:
        df = pd.DataFrame(list(reader(handle)))
    ```
    `pypfb` reads the same files if you prefer its PFB-aware API.

### Sampling an Export

Pass `sample=True` to `buildQuery` to ask the server for a sample of the
export. It is a quick way to check column names and value formats before you
pull everything:

```python
preview = picsure.buildQuery(phenotypicFilter=my_filter, sample=True)
df = session.runQuery(preview, type="participant")
session.exportAsPFB(preview, "my_cohort_sample.pfb")
```

A sample holds at least 100 participants by default. The server sets that
number, not the adapter, and a deployment can configure a different one. The
participants are taken in turn from each study you can access. A cohort at or
below that size comes back whole, so a sample of a small cohort is the cohort.
Cells in a sample can be empty, and a sample may not represent the whole
dataset, so do not draw conclusions about the cohort from it.

A sample works with `"participant"`, `"timestamp"` and `exportAsPFB`. When
the server refuses a sample query it answers HTTP 400, which raises
`PicSureValidationError`. That can mean one of four things:

- The session is open access. Open-access sessions cannot sample.
- The server predates the option and does not know `sample`.
- The server has sampling switched off. The error type in the response is
  `sample_disabled`, and the message says sample datasets are not available
  in this PIC-SURE environment.
- The result type is not a dataframe type. Counts and every other result
  type refuse a sample.

The download waits when the server reports that the result is not ready, for
example because the export is being run again after a change to your access.
The adapter goes back to polling status and downloads again once the result
is available. That wait counts against the same time budget as the rest of
the export, the `timeout` given to `connect()`.

To save a sample query with `saveQueryByName`, save it as one of the
dataframe types by passing `type`:

```python
preview = picsure.buildQuery(phenotypicFilter=my_filter, sample=True)
qid = session.saveQueryByName(preview, "Cohort preview", type="participant")
```

`saveQueryByName` saves a query as a count unless you pass `type`, and the
adapter sends whatever you ask for. The server refuses a sample count, so
saving a sample query without a dataframe `type` raises
`PicSureValidationError` with the server's message and saves nothing.

A saved sample query keeps the flag when you load it with `loadQueryByID`,
whether the adapter or the PIC-SURE web UI saved it. It always comes back as
a `Query` with `sample`
set to `True`. If you rebuild a query by hand from the loaded query's
`.phenotypicFilter`, `buildQuery` starts from `sample=False`, so pass
`sample=True` again:

```python
loaded = session.loadQueryByID(qid_from_the_ui)
rebuilt = picsure.buildQuery(
    phenotypicFilter=loaded.phenotypicFilter,
    includeConcepts=[extra_path],
    sample=True,
)
```

## Saving a Query by Name

On authorized deployments, you can persist a query to your user
profile under a display name. `saveQueryByName` submits the query and
associates the name with it server-side, returning the PIC-SURE query
ID:

```python
qid = session.saveQueryByName(my_query, "Cohort 2026-Q2")
```

The returned `qid` is the same UUID you'd pass to `loadQueryByID` or
`runQueryByID` later:

```python
restored = session.loadQueryByID(qid)
df = session.runQueryByID(qid, type="participant")
```

Without a `type`, `runQueryByID` runs the query as the type it was
saved as. `saveQueryByName` saves a query as a count unless you pass it
a `type`, so name the type you want for those. A dataset saved for export
in the PIC-SURE UI comes back as participant (or timestamp) rows with just
its ID:

```python
df = session.runQueryByID("22222222-3333-4444-5555-666666666666")
```

To save a query as another result type, pass `type` to `saveQueryByName`.
It takes every type `runQuery` takes, and `"pfb"` for a PFB export:

```python
qid = session.saveQueryByName(my_query, "Cohort rows", type="participant")
qid = session.saveQueryByName(my_query, "Cohort PFB", type="pfb")
```

Saving submits the query to the server, so a `"participant"`,
`"timestamp"` or `"pfb"` save starts that export on the server.
`saveQueryByName` returns as soon as the name is stored. It does not wait
for the export and does not download it. Use `runQueryByID` or
`exportAsPFB` for the data.

The server decides whether a query can be saved as the type you chose.
When it refuses, `saveQueryByName` raises `PicSureValidationError` with
the server's message and saves nothing.

By default, saving a second time with the same name raises
`PicSureValidationError`. To repoint the existing record at a freshly
built query, pass `overwrite=True`:

```python
qid = session.saveQueryByName(refined_query, "Cohort 2026-Q2", overwrite=True)
```

Constraints (validated client-side, mirrored from the backend
`NamedDataset` contract):

- `name` is required, non-empty, max 255 characters.
- Allowed characters: letters, digits, spaces, and ``- _ \ / ? + = [ ] . ( ) : " '``.

!!! note
    `saveQueryByName` is not supported on open-access deployments —
    the `/picsure/operations/dataset/named` endpoint requires an
    authenticated principal.

## Simple Queries

You can pass a single clause directly to `runQuery` — you don't have
to wrap it in a group first:

```python
sex = picsure.buildClause("\\phs1\\sex\\", type=PhenotypicFilterType.FILTER, categories="Male")

# This works — no buildClauseGroup needed for simple queries
count_result = session.runQuery(sex, type="count")
count = count_result.value  # None if suppressed; check count_result.cap
```

## Error Handling

If something goes wrong, you'll get a clear error message:

```python
# Invalid query type
session.runQuery(my_query, type="invalid")
# PicSureValidationError: 'invalid' is not a valid query type. Pass a
# QueryType member or one of: count, participant, timestamp, cross_count,
# variant_count, variant_list, vcf_excerpt, aggregate_vcf_excerpt.
```

Researchers don't need to write try/except blocks. The error messages
tell you what happened and what to do about it.
