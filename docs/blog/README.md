# Course blog post

The final project's blog post for the
[AC215 projects site](https://harvard-iacs.github.io/AC215-Projects/submit.html):
[index.qmd](index.qmd) (a Quarto page) and its images. It is kept here so the
team can edit it next to the code; the published copy is submitted to the
course repository (below).

## Rules from the course submission page

- 600–800 words, for a general audience: problem, solution, technical
  approach and impact. The draft is about 710 words without image captions.
- `cover.jpg` is 1200×675; every image is under 1 MB and has alt text
  (`fig-alt`).
- Front matter must keep `title`, `subtitle`, `description`, `author`,
  `categories` (3–5), `image`, `image-alt` and `other-links` (the public GitHub
  repository and the demo video).
- No `YOUR-` placeholders may remain: fill in teammates' full names and the
  video ID before submitting. The GitHub repository must be public.

## Edit and preview

```bash
quarto preview docs/blog/index.qmd     # live preview in the browser
```

To replace a screenshot (for example after a dashboard redesign), save the new
PNG under the same name and check its size stays under 1 MB
(`ls -lh docs/blog`); update the caption and `fig-alt` if what it shows changed.
Rendered output (`index.html`, `index_files/`) is ignored by Git.

Count words (body text, without front matter and alt text):

```bash
python3 - <<'PY'
import re; s = open("docs/blog/index.qmd").read().split("\n---\n", 1)[1]
s = re.sub(r'\{fig-alt="[^"]*"\}', "", s); s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
print(len(re.findall(r"[A-Za-z0-9][\w'’.-]*", s)), "words")
PY
```

## Submit

Fork [Harvard-IACS/AC215-Projects](https://github.com/Harvard-IACS/AC215-Projects),
copy this folder (without this README and rendered output) to
`projects/ac215-fall-2026/bridgewatch/`, and open a pull request, following the
course's submission page.
