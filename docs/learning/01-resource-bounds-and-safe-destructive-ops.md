# Chapter 1: Bounding work before you do it, and never deleting as a side effect

This chapter covers two milestones:

- **M-01** (CampusAgent calculator)
- **M-02** (CampusBrain vector store)

Both milestones teach the same lesson: **a system should not let one cheap request cause an expensive or irreversible effect.**

---

## Part A — M-01: The calculator that could freeze the server

### 1. What it is
CampusAgent's `calculator` tool lets the LLM compute things like `7.4 >= 6.5`. It has to evaluate expressions that come from untrusted text, because the model writes them and the model can be steered by a prompt.

### 2. Why it is needed
LLMs are bad at arithmetic. A tool that is deterministic and safe is how agents get numbers right.

### 3. The problem
The old guard said "the exponent must be a literal ≤ 100". That sounds safe. But exponents **multiply** when powers nest:

```
9 ** 99                      → ~95 digits
(9 ** 99) ** 99              → 9^(99²)  ≈ 9,400 digits
((9 ** 99) ** 99) ** 99      → 9^(99³)  ≈ 925,000 digits   (measured: 247 ms, 3,075,776 bits)
(((9 ** 99) ** 99) ** 99) ** 99 → 9^(99⁴) ≈ 90,000,000 digits (would freeze the process)
```

Every individual `**` passes the check, but the total work grows like 99ⁿ.

**Why the 5-second tool timeout didn't save us.** CPython executes a big-int multiplication as **one C function call**, and it holds the **GIL** while doing so. The timeout runs on another thread, and that thread cannot run (or interrupt anything) until the C call returns. So the only real defence is to **never start** the operation.

### 4. How the fix works internally
We replaced `eval()` with our own interpreter, `_eval()` in [calculator.py](../../../CampusAgent/backend/app/tools/calculator.py). It walks the AST node by node, so it has a checkpoint between every operation and can **predict** the size of each result before computing it:

```python
def _check_binop_size(op, left, right):
    if isinstance(left, float) or isinstance(right, float):
        return                                   # floats overflow to inf, caught later
    if isinstance(op, ast.Mult):
        if left.bit_length() + right.bit_length() > MAX_RESULT_BITS:
            raise _too_big()
    elif isinstance(op, ast.Pow) and right > 0:
        if left.bit_length() * right > MAX_RESULT_BITS:
            raise _too_big()
```

### 5. The mathematics
- `bits(a × b) ≤ bits(a) + bits(b)`. Example: 10 has 4 bits, 10 × 10 = 100 has 7 bits, and 7 ≤ 8.
- `bits(aⁿ) ≤ n × bits(a)`. This follows because aⁿ = a × a × … × a (n times).
- `bits(a + b) ≤ max(bits(a), bits(b)) + 1`. Addition can only add one bit, so it cannot blow up.
- The cap is 3322 bits. Since log₂(10) ≈ 3.32, 3322 bits ≈ 1000 decimal digits. That sits below CPython's **4300-digit** limit for `int → str`, so any result we produce can also be printed.

### 6. Dry run: `((9 ** 99) ** 99) ** 99`
```
_eval(Pow(Pow(Pow(9,99),99),99))
  _eval(Pow(Pow(9,99),99))
    _eval(Pow(9,99))
      check: bits(9)=4, 4*99 = 396 ≤ 3322   ✅ compute → 9^99 (314 bits)
    check: 314 * 99 = 31,086 > 3322          ❌ raise UnsafeExpression
```
The expensive power is never computed. Measured: rejected in **0.06 ms**.

### 7. Two extra bugs found while reading the code
- `(-8) ** 0.5` gives a **complex** number in Python, and `json` cannot encode complex values.
- `1e308 * 10` gives `inf` without raising anything, and Postgres JSONB rejects `Infinity`.

The observation is written to `steps.output` (JSONB), so in both cases the tool reported `ok=True` and the **run then crashed at persistence**. The fix rejects both results at the end of `evaluate()`.

### 8. Alternatives considered
| Option | Why not |
|---|---|
| Ban nested `**` | `(2*9**99)**99` and large literal bases still overflow the 4300-digit limit |
| Run each eval in a subprocess with CPU and memory rlimits | adds about 50 ms of overhead per call; `resource` does not exist on Windows; heavyweight for arithmetic |
| `sympy` / `numexpr` | a large dependency for a 7-operator language |
| **Our own interpreter with pre-checks** ✅ | provably bounded, no `eval`, about 100 lines |

### 9. Trade-offs
- **Pro:** worst-case cost is now a few multiplications of ≤ 3322-bit numbers, which is microseconds. There is no `eval` left in the code.
- **Con:** we now own an interpreter, so its semantics must match Python's. That is why `test_interpreter_matches_python_semantics` exists: it covers chained comparisons, `or`/`and` returning operands, and floor division with negative numbers.

### 10. Security
This is an **algorithmic-complexity DoS** (OWASP: Unrestricted Resource Consumption). The general rule is: **bound the output, not just the input.** A 25-character input produced a 90-million-digit output.

### 11. Failure scenarios still possible
- Float math such as `sqrt` of a huge float raises `OverflowError`, and the tool already catches it and reports a failure.
- A fixed cap of 1000 digits could in theory reject a legitimate calculation. That is very unlikely for campus questions.

### 12. Testing
- `test_oversized_result_is_rejected_before_it_is_computed` asserts that rejection takes **< 0.5 s**. A test that only checked the exception type would still pass if the code computed the number first and then rejected it.
- Red phase: the new tests were run against the old code first, and they failed for the reasons we expected.

### 13. Industry parallel
Spreadsheet engines, the calculators inside search engines, and the "code interpreter" features of LLM products all have to bound computation that untrusted input can trigger. Regex engines have the same issue (ReDoS), which is why RE2 guarantees linear time.

---

## Part B — M-02: A search that could delete your whole index

### 1. What it is
CampusBrain stores each org's chunk embeddings in a Qdrant collection named `org_{id}`. Every collection has a fixed vector size, for example 768.

### 2. The problem
```python
def ensure_collection(org_id):           # OLD
    ...
    if existing_dim != dim:
        _client.delete_collection(name)  # 💥
        _create(name, dim)
```
`semantic_search()` called this on **every query**, including anonymous chat queries.

Measured against real Qdrant: 50 points before, **0 points after one search** that followed an `EMBEDDING_DIM` change. After that, `best_semantic_score` is 0, so the refusal guardrail refuses every question. The chatbot looks alive but knows nothing, and nothing in the logs says why.

### 3. Principle
> **Reads must not write. Destructive operations must be explicit, previewed and authorised.**

The original code was well-intentioned: "self-heal the mismatch". But self-healing that destroys data is the most dangerous kind of automation.

### 4. How it works now
```
                   ┌──────────────────────────┐
search ───────────▶│ collection_ready_for_    │── missing ──▶ return [] (create nothing)
                   │ search(org)              │── mismatch ─▶ raise EmbeddingDimensionMismatch
                   └──────────────────────────┘── ok ───────▶ cache as verified, search
upsert ───────────▶ ensure_collection(org)     ── missing ──▶ create
                                               ── mismatch ─▶ raise (never delete)
operator ─────────▶ ingest.py --recreate-collection --org-id N   (preview: "50 vectors at 768-d")
                    ingest.py --recreate-collection --org-id N --yes  (drop + create, logged)
```
Code: [vector_store.py](../../../CampusBrain/backend/app/infrastructure/vector_store.py), [ingest.py `recreate_collection_cmd`](../../../CampusBrain/tools/ingest.py).

### 5. Bonus: caching the verification
A collection's vector size cannot change in place, so once we have verified it we never need to check it again in that process. This removes 2 network round trips from every search (`collection_exists` + `get_collection`). `test_matching_collection_is_verified_once_then_cached` asserts that exactly 2 calls happen across 10 operations. The cache is invalidated by the only two functions that can change the answer: `delete_collection` and `recreate_collection`.

### 6. Alternatives
| Option | Trade-off |
|---|---|
| Keep auto-recreate, but only on upload | still destroys data silently, just later |
| Auto-migrate (re-embed everything in the background) | correct in the long run, but needs the M-10 re-index API, and it is expensive and slow, so it should be a deliberate job |
| A new collection per dimension (`org_1_d3072`) with a blue/green switch | the best production answer for zero-downtime model changes; planned with M-10 and M-14 |
| **Fail loudly, rebuild explicitly** ✅ | simple and safe; the operator stays in control |

### 7. Failure scenarios now
- After a config mistake, chat returns 500 with an actionable error in the logs, **and all data is intact**. Fixing the config fixes chat.
- After a deliberate rebuild, search is empty until the documents are re-indexed. Documents uploaded through the API cannot be re-indexed until M-10.

### 8. Industry parallel
Database migration tools never drop columns implicitly, and `terraform plan` shows changes before `apply`. Elasticsearch handles a mapping change through reindex-into-a-new-index plus an alias swap, which is the blue/green pattern above.

---

## Interview questions (with model answers)

1. **Why couldn't a 5-second timeout stop the calculator DoS?**
   Big-int ops run as one C call that holds the GIL. The watchdog thread cannot pre-empt it, so the work has to be prevented, not interrupted.
2. **How do you bound a computation you haven't run yet?**
   Use algebraic upper bounds on the result size, such as bits(a·b) ≤ bits(a)+bits(b) and bits(aⁿ) ≤ n·bits(a), and check them before every operation.
3. **Why remove `eval()` even after validating the AST?**
   `eval` executes the whole tree as one opaque call, which leaves no point at which to check intermediate results. An interpreter gives you a checkpoint at each node.
4. **What is wrong with "self-healing" that deletes data?**
   It turns a configuration mistake into data loss, and it hides the cause. Healing should be explicit, previewable, logged and reversible.
5. **Why should a read endpoint never create resources?**
   Anonymous callers could make the system create state for any name they can guess, which is a resource-exhaustion and enumeration risk. Reads should also be safe to retry.
6. **How would you change embedding models with zero downtime?**
   Write a new collection with the new dimension in parallel, re-embed in the background, evaluate retrieval quality, then switch an alias or a config pointer. Keep the old collection until the rollback window closes.

## Resume bullet (only what is evidenced)
- Fixed an algorithmic-complexity DoS in an LLM agent's tool sandbox by replacing `eval` with a bounded AST interpreter. Attack inputs that previously caused unbounded CPU and memory use are now rejected in under 0.1 ms. Covered by 23 regression tests.
- Eliminated a silent data-loss path in a multi-tenant RAG service, where an embedding config change caused the next search to delete an org's entire vector index (reproduced: 50 → 0 vectors). Replaced it with fail-loud checks and a previewed, operator-only rebuild command, and validated the fix against a real Qdrant.
