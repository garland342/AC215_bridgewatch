# Fixed: task message reviews every release since the pinned version

Agent report for the openai-python **v3.42.0** release event
([`contracts/examples/openai-python-release.json`](../../contracts/examples/openai-python-release.json)),
investigating the illustrative app in [`../openai-decisions-app/`](../openai-decisions-app/)
(pinned to `openai==3.36.1`). Model `gemini-3.5-flash` (Vertex AI, location `global`).
The report below is the agent's output, unedited apart from removing library warnings.
Expected findings: [`../README.md`](../README.md).

Run on 2026-11-02 in Docker, the product path: the app was uploaded with `POST /repos` and the
agent container investigated `/data/repos/<repo_id>/src`, with the envelope piped in. The task
message now asks for the pinned version first, every release between it and the new one, and
"versions reviewed" / "call sites checked and unaffected" in the report. **Correct result.**

Tool use: `event f39c4c3bf43d (release v3.42.0); tools used: list_files x1, read_file x4, search_code x1, search_documentation x10`

---

### Investigation Report

An upstream update of `openai` (from `3.36.1` to `3.42.0`) was detected. We have evaluated the repository and determined that it **is affected** by a breaking change introduced in version `3.37.0`.

---

### 1. Pinned & Target Versions
* **Current Pinned Version:** `openai==3.36.1` (found in `requirements.txt`)
* **Target Upstream Version:** `openai==3.42.0`

---

### 2. Versions Reviewed (3.36.1 to 3.42.0)
We reviewed all releases between the pinned version `3.36.1` (exclusive) and `3.42.0` (inclusive):
* **`3.37.0`**: **CONTAINS BREAKING CHANGES**. The `question.instructions` property in Decisions Live response models can now be a string or a list of structured parts (text, image, or JSON). Direct string operations on `question.instructions` without checking the type first will fail when the structured list is received.
* **`3.38.0`**: Added prompt cache lifetimes, expanded Live Decision item and question types. (No breaking changes)
* **`3.39.0`**: Added `gpt-6.1-terra` model identifier. (No breaking changes)
* **`3.40.0`**: Added prompt cache breakpoint TTL options. (No breaking changes)
* **`3.41.0`**: Realtime input updates, agent filtering, and tool usage models. (No breaking changes)
* **`3.42.0`**: Agent context compaction settings, experimental time awareness, image edit markup overlays, etc. (No breaking changes)

*Evidence:* Upstream `CHANGELOG.md` entry for [v3.37.0](https://raw.githubusercontent.com/openai/openai-python/190dd5aee1053dd2093d2a5c3937f604860310a3/CHANGELOG.md).

---

### 3. Affected Call Sites
* **`app/decisions.py:10`**
  ```python
  for question in response.questions:
      text = question.instructions.strip()
  ```
  * **What changed:** `question.instructions` can now return either a `str` or a list of structured parts. Since `app/decisions.py` directly calls `.strip()` assuming it is a `str`, it will raise an `AttributeError` when a list of parts is returned.

---

### 4. Unaffected Call Sites Checked
* **`app/images.py:8`**
  ```python
  result = client.images.generate(
      model="gpt-image-1",
      prompt=f"A clean product photo of {product_name} on a white background",
      size="1024x1024",
  )
  ```
  * **Status:** Checked and unaffected. There are no breaking changes associated with `client.images.generate` in the reviewed versions.

---

### 5. Recommendations

We recommend making the following changes:

1. **Update `requirements.txt`** to point to the new target version:
   ```text
   openai==3.42.0
   ```

2. **Update `app/decisions.py`** to check whether `question.instructions` is a string or a list of structured parts, and parse both cases correctly:

   ```python
   """Turn a Live decision response into checklist items for support agents."""

   from openai import OpenAI

   client = OpenAI()


   def checklist(response_id: str) -> list[str]:
       response = client.live.responses.retrieve(response_id)
       items = []
       for question in response.questions:
           instructions = question.instructions
           if isinstance(instructions, str):
               text = instructions.strip()
           else:
               # Handle structured list (text, image, or JSON parts)
               parts = []
               for part in instructions:
                   if isinstance(part, str):
                       parts.append(part)
                   elif hasattr(part, "text") and part.text:
                       parts.append(part.text)
                   elif isinstance(part, dict) and part.get("text"):
                       parts.append(part["text"])
               text = "".join(parts).strip()

           if text.lower().startswith("optional"):
               continue
           items.append(text.rstrip(".") + "?")
       return items
   ```
