# Overpass QL compliance

The shim answers Overpass QL over the filtered dataset. This file records what
it implements, what it refuses, and the measured agreement with a real Overpass
instance — so "is it compliant?" has an answer that can be checked rather than
asserted.

## What is implemented

The query language is parsed properly (tokenizer + recursive descent, `ql.py`),
not pattern-matched. That distinction matters: the previous version matched a
list of examples and rejected everything else, including constructs the
deployed consumers would eventually need.

| Area | Supported |
|---|---|
| Settings | `[out:json]`, `[out:xml]`, `[timeout:]`, `[maxsize:]`, `[bbox:]` |
| Selectors | `node`, `way`, `rel`/`relation`, `nwr`, `nw`, `wr`, `nr` |
| Tag filters | `["k"]`, `["k"="v"]`, `["k"!="v"]`, `["k"~"re"]`, `["k"!~"re"]`, `[!"k"]`, `[~"kre"~"vre"]` |
| Spatial | `(s,w,n,e)`, `[bbox:s,w,n,e]`, `(around:r,lat,lon)`, `(poly:"...")` |
| Id | `(id)`, `(id1,id2,...)` |
| Sets | `->.name`, `.name` |
| Recursion | `>`, `<`, `>>`, `<<` |
| Statements | union `( ... )` with optional `->name` |
| Output | `out` with `ids`, `skel`, `body`, `tags`, `meta`, `count`, `center`, `geom`, optional `qt` and `N`, in JSON and XML |

Two details worth stating because they are easy to get wrong in the same way:

* `["k"]` means *this exact key*, not a key starting with `k`. A prefix match
  would silently answer a different question.
* `["k"!="v"]` matches objects where `k` is **absent** as well as those where it
  differs. That is Overpass's rule, not SQL's `<>`.

## What is refused, and why

Refused constructs raise a 400 naming the construct. They are never answered
with an empty result: an empty answer is indistinguishable from a true one, and
a client would report "intermittently broken" instead of "this query is not
supported".

| Refused | Reason |
|---|---|
| `area`, `is_in` | no area objects are stored |
| `[date:]`, `[diff:]`, `[adiff:]`, `timeline`, `retro` | the database stores current state only |
| `foreach`, `if`, `make`, `convert`, `lrs`, `eval`, `compare` | not implemented |
| `[out:csv(...)]` | field lists not implemented |

## Two gaps that are not about the language

**The dataset is filtered.** The database holds entities carrying
`communication:amateur_radio*` and the objects they reference — nothing else.
A query about restaurants cannot be answered, and a query like
`["communication:amateur_radio:pota"!="DE-0133"]` matches only the published
entities where a whole-planet Overpass would also match six million unrelated
dependency objects. No amount of parser work closes this; it is the shape of
the dataset. Selectors therefore filter on `retained`.

**`out meta` is partial.** The tables store `version` but not `timestamp`,
`changeset`, `uid` or `user`. A real Overpass emits all five. Adding them means a
schema change plus a backfill over 6.5 million rows, so it is a separate
decision rather than something to slip in here.

## Measured agreement

`tools/conformance.py` runs a corpus against this shim and a real Overpass
instance and reports where they differ. Run it against the deployed pair:

```sh
python tools/conformance.py --shim http://127.0.0.1:8099 \
                            --oracle https://overpass.ea7klk.es
```

Result at the time of writing: **5 of 14 queries byte-for-byte, 14 of 14
explained**. Every difference falls into one of four classes:

| Class | Queries | Explanation |
|---|---|---|
| Data drift | count by tag+bbox, regex, missing-tag, union | this instance serves 16 more relations than the reference (superroutes whose members it cannot measure) |
| Dataset boundary | not-equals | the reference also matches six million dependencies that are not part of the published dataset |
| Reference quirk | id list | the reference returns 400 for `node(1,262686)`; this shim answers it |
| Identity | XML, `out N` ordering | the generator string is ours, and Overpass does not specify an order for `out N` |

Not one remaining difference is a defect in the query language. The claim this
supports is narrow and worth stating exactly: **the shim implements the language
correctly over the data it holds**. It is not a drop-in replacement for a
full-planet Overpass, and it cannot be, because it does not hold a planet.
