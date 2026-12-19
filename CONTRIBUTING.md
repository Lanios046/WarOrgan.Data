# Contributing

Thanks for helping improve the dataset. Outstanding work is tracked as [GitHub issues](https://github.com/Lanios046/WarOrgan.Data/issues), and faction changes go to the faction's group branch (`faction/imperium`, `faction/space-marines`, `faction/chaos` or `faction/xenos`).

## Formatting JSON files

Keep the existing JSON format so pull requests show only real data changes. Many editors reformat JSON on save, for example by putting short arrays on one line, and that can turn a small fix into thousands of changed lines.

The repository format is what `jq --indent 2` produces:

- two-space indentation
- every array item and object property on its own line
- keys in their existing order
- UTF-8, keeping the byte order mark (BOM) if the file already has one

Before committing, run the command below on each JSON file you changed. It only changes layout, never values.

### Install jq

You need jq 1.7 or newer. Check with `jq --version`.

**Linux**

```bash
sudo apt install jq
```

On Fedora use `sudo dnf install jq`, and on Arch `sudo pacman -S jq`. If your distribution has an older version, download a binary from the [jq releases page](https://github.com/jqlang/jq/releases).

**Windows**

```powershell
winget install jqlang.jq
```

Open a new terminal afterwards so `jq` is on your path. Run the format command in Git Bash, which comes with [Git for Windows](https://git-scm.com/download/win), not in PowerShell or Command Prompt.

**macOS**

```bash
brew install jq
```

### Format a file

From the repository root, set `f` to the file you changed, for example the Drukhari roster:

```bash
f="WarOrgan.Data.BuildDataset/Assets/WH40K11e/Rosters/Drukhari.json"; { head -c3 "$f" | cmp -s - <(printf '\xef\xbb\xbf') && printf '\xef\xbb\xbf'; jq --indent 2 . "$f"; } > "$f.tmp" && mv "$f.tmp" "$f" || rm -f "$f.tmp"
```

If jq reports a parse error, the file is not valid JSON and is left unchanged; fix the error and run it again.

Then check the diff contains only your intended changes:

```bash
git diff --stat
```

A few roster files have no newline at the end, so formatting them may also add one. That is fine to commit. Line endings are handled by Git, so CRLF or LF in your working copy makes no difference.

### Format automatically

`tools/format-json.sh` does the same thing for every dataset JSON file, or for the files you pass it. Add `--check` to report unformatted files without changing them. A GitHub Action runs the check on pull requests and branch pushes.

To format staged JSON files on every commit, enable the pre-commit hook once per clone (needs `jq`, and Git Bash on Windows):

```bash
git config core.hooksPath tools/hooks
```

### Build

Check the dataset still builds with `0 errors`:

```bash
dotnet run --project WarOrgan.Data.BuildDataset -c Release
```

## Wargear picked more than once

War Organ won't let you pick a choice in one option group if another group on the same model already has that exact choice picked, even when the groups replace different weapons. Groups that only share an item inside different choices are fine (the Baneblade's sponsons work). A single group with `Max: 4` that replaced one weapon also allowed only one pick on the Coldstar Commander.

This block is useful when GW allows only one of an item (for example "a model cannot be equipped with more than one electroscourge"): keep that item's real key in every group.

When a model can take the same weapon several times (for example "up to three of the following, and can take duplicates", or two arms that can each take the same weapon), give each extra slot its own alias keys. An alias shows the normal name and grants the real weapon profile:

```json
{
  "Key": "additional plasma rifle 2",
  "DisplayName": "Plasma Rifle",
  "Cost": 0,
  "GrantsWeapons": ["plasma rifle"]
}
```

- Add one alias per weapon per slot to `UnitComposition.WargearDefinitions`, numbered by slot (`additional plasma rifle 1`, `2`, `3`).
- Each extra slot is its own `"Max": 1` group listing only that slot's aliases.
- Keep the real keys in the replacement group and for items that can't be duplicated, so the app still stops them being picked twice.
- Nothing caps the total number of weapons across separate slots, so mention any overall limit in the unit's rule text if needed.

The Commander in Coldstar Battlesuit and Commander in Enforcer Battlesuit in `T'au Empire.json` use this (issue 370).

The build warns ("identical wargear choices in more than one option group") for every model where two option groups share an identical choice, naming the unit, model, the groups' replaced wargear and the shared choices. It stays a warning because some overlaps are intended; check each one against the rule above.
