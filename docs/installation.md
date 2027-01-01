# Installation

## Requirements

- Python 3.11 or newer
- `bash`; on Windows, use Git for Windows or WSL

No Docker. No admin rights. No GitLab account.

## Install with pipx (recommended)

[pipx](https://pipx.pypa.io/) installs command-line tools in isolated environments so they don't interfere with your project dependencies.

```bash
pipx install bitrab
```

For native speedups on systems where extra compiled dependencies are acceptable:

```bash
pipx install 'bitrab[fast]'
```

Verify:

```bash
bitrab --version
```

## Install with pip

```bash
pip install bitrab
```

Optional extras:

```bash
pip install 'bitrab[fast]'
pip install 'bitrab[all]'
```

Or into a virtual environment:

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install bitrab
```

## Install from source

```bash
git clone https://github.com/matthewdeanmartin/bitrab.git
cd bitrab
pip install -e .
```

## Windows notes

Bitrab runs jobs using `bash`. On Windows, install [Git for Windows](https://git-scm.com/download/win), which ships
`bash.exe`. If bitrab does not find it, set `BITRAB_BASH_PATH` to its full path.

WSL works too, if you install and run bitrab inside it, as on any Linux machine. What does not work is bitrab installed on
Windows using WSL's `bash.exe`, because that cannot see Windows-style paths.

Scripts in your `.gitlab-ci.yml` run in that `bash`, so standard Unix shell syntax works.
