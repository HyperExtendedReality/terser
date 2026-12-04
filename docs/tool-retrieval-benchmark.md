# Labeled catalog retrieval benchmark

Run the local synthetic example from the repository root:

```sh
python scripts/benchmark_tool_retrieval.py scripts/fixtures/tool_retrieval_synthetic.json --k 3
```

The input is a JSON object with a `tools` array of complete MCP declarations and a
`queries` array. Each query has nonempty `query` text and a nonempty `relevant`
array of unique tool names. It can also include an `avoid` array for known
irrelevant or sensitive tools whose appearance in search results is tracked.
`relevant` and `avoid` must contain different, known tool names. The optional
`label` is included in the report. Keep fixtures local and free of credentials.

The report includes each returned tool name, recall@k, precision@k, elapsed local
search time, exact-declaration hydration checks, and the number of labeled queries
that exposed an `avoid` tool. Precision uses the requested `k` as the denominator
even if the search returns fewer results. Results depend on supplied labels and
catalogs; the six-query example is a smoke test, not a representative quality
measurement. Use larger independently labeled held-out catalogs for comparison.

This benchmark neither calls tools nor verifies per-tool authorization. An
`avoid` result indicates only that a name appeared in retrieval, not that it was
called or that authorization failed. It also does not compare provider-native or
eager discovery, run agents, report provider token usage, or establish a causal
token or cost saving.
