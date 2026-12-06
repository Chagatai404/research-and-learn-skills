# Math in worksheet prompts

Put inline formulas between single dollar signs. Use LaTeX notation in the worksheet spec. LuaLaTeX receives the validated formula verbatim. Typst receives a deterministic translation of the same syntax.

| Construct | Accepted input |
| --- | --- |
| Variables and numbers | Single ASCII letters, integers and decimal numbers |
| Greek | All 24 letters in lowercase and uppercase, from `\alpha` and `\Alpha` through `\omega` and `\Omega`, including `\omicron` and `\Omicron`. Variant forms are `\varepsilon`, `\vartheta`, `\varpi`, `\varrho`, `\varsigma` and `\varphi`. |
| Fractions and roots | `\frac{a}{b}`, `\sqrt{2}` |
| Scripts | `x^{\theta-1}`, `\sum_{i=1}^{n}`, `x^2`, `x^\dagger`. A single letter, digit or symbol command can appear without braces. |
| Dirac notation | `\ket{\psi}`, `\bra{x}`, `\braket{x}{y}`, `\|x\rangle`, `\langle x\|` |
| Operators and relations | `+`, `-`, `*`, `/`, `=`, `<`, `>`, `\otimes`, `\oplus`, `\dagger`, `\cdot`, `\times`, `\pm`, `\le`, `\ge`, `\ne`, `\approx`, `\sim`, `\in`, `\to`, `\infty`. The aliases `\leq`, `\geq` and `\neq` are also accepted. |
| Calculus | `\sum`, `\prod`, `\int`, `\partial`, `\nabla` |
| Accents | `\hat{x}`, `\bar{x}`, `\tilde{x}`, `\vec{x}`. A single letter, digit or symbol command can appear without braces, as in `\hat\theta`. |
| Letter styles and names | `\mathbb{E}` accepts one ASCII letter. `\mathrm{MLE}` and `\operatorname{Var}` accept one or more ASCII letters. Use `\theta` for Greek theta and `\mathrm{theta}` for a literal upright name. |
| Delimiters and punctuation | `(` `)`, `[` `]`, `\{` `\}`, vertical bars, commas, periods, `\langle` and `\rangle`. Use paired scalable delimiters such as `\left( ... \right)`, `\left\{ ... \right\}`, or `\left[ ... \right)`. |
| Ellipses | `\ldots` and `\cdots` |

Brace groups and paired parentheses, brackets and scalable fences can nest up to eight levels. Use one line per formula. The validator rejects syntax outside this table, including unknown commands, TeX comments and parameter markers, and unbalanced grouping. Words outside the letter-style commands are rejected.

Quantum example

    Is $(|00\rangle+|11\rangle)/\sqrt{2}$ separable?

Statistics example

    Find the MLE of $\theta$ for $f(x)=\theta x^{\theta-1}$ on $(0,1)$ and compute $\mathbb{E}[\hat\theta]$.

Automatic compilation tries the available Typst compiler first and falls back to LuaLaTeX if Typst cannot typeset a valid worksheet. Use `engine="latex"` to select LuaLaTeX directly.
The LuaLaTeX template uses AMS math and the Latin Modern Math font through `fontspec` for lowercase blackboard-bold letters.
