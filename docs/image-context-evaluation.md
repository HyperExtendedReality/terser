# Image-context evaluation (experimental)

`python scripts/benchmark_image_context.py paired-results.json` evaluates manually
collected text and image responses offline. It does not render images, call a model,
or enable image encoding. A matching, reproducible experiment should use the same
questions and expected answers in both arms, document the model, image dimensions,
prompt and factsheet for each run, and collect actual provider usage where available.
Include byte-exact identifiers, numbers, missing-fact questions and realistic task
checks; a good gist score does not establish exact recovery.

Fixture format (token counts must be disjoint; do not include cache reads again in
uncached input, or image tokens again in either text-input category):

```json
{
  "rates_per_million": {"uncached_input": 4, "cached_input": 0.4, "image_input": 4, "output": 20},
  "cases": [{"id": "case-1", "expected": "1234abcd",
    "text": {"answer": "1234abcd", "usage": {"uncached_input": 1000, "cached_input": 100, "image_input": 0, "output": 20}},
    "image": {"answer": "1234abed", "usage": {"uncached_input": 100, "cached_input": 0, "image_input": 200, "output": 20}}}]
}
```

Rates are illustrative, not current provider prices. Omit the entire `rates_per_million`
object if unknown: the result then reports null cost. Include all four usage counts
for each arm, using zero only when measured to be zero. The report gives exact string
accuracy, token totals and costs calculated from supplied inputs; it does not validate
model identity, provider accounting, prices, sample representativeness or task success.
Case IDs appear in the report, but answer strings do not. Keep fixtures local and use
non-sensitive case IDs. A favorable small sample does not establish production safety.
