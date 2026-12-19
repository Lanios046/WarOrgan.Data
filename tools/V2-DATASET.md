# WarOrgan v2 dataset (local reference)

The WarOrgan v2 Android app ships its own built-in 11th Edition dataset. It is the app author's own data, so it shows how the author represents rules in the data model and which features the app reads. That makes it useful evidence for `blocked` issues (see issue #345).

Rules:

- **Never commit the app package or the extracted files.** The repository is public and the data belongs to the app's author. `OldVersion/` is gitignored.
- Use it as evidence of structure and app support only. It predates the GW app data (`GWSource/dump.json`), so take content from GW data and the faction packs as usual. Never copy v2 records into the dataset, and ask the owner before reusing anything.

## Requirements

- The .NET 10 SDK, the same one used to build the dataset. The extractor is a single-file .NET app, so nothing else needs installing.
- A copy of the WarOrgan v2 Android app package (`com.zenchovey.warorgan`):
  - either an `.xapk` from an APK mirror site,
  - or the split APKs pulled from your own device with `adb` (`adb shell pm path com.zenchovey.warorgan`, then `adb pull` each path).

  You need the base APK and the architecture split, for example `config.arm64_v8a.apk`.

## Extract

Run these from the repository root. Put the package in `OldVersion/` first. The tool writes `OldVersion/v2-dataset-<version>/<Faction>.json`; 1.2.8.0 of the app gives dataset 1.2.16.0 (64 files).

The tool accepts an `.xapk`, a single architecture split `.apk`, or a folder of `.apk` files. Add `--out <folder>` to write somewhere other than `OldVersion/`.

### Linux and macOS (bash or zsh)

```bash
mkdir -p OldVersion
```

```bash
cp ~/Downloads/<app>.xapk OldVersion/
```

```bash
dotnet run tools/extract-v2-dataset.cs -- OldVersion/<app>.xapk
```

```bash
ls OldVersion/v2-dataset-*
```

### Windows (PowerShell)

```powershell
New-Item -ItemType Directory -Force OldVersion
```

```powershell
Copy-Item "$HOME\Downloads\<app>.xapk" OldVersion\
```

```powershell
dotnet run tools/extract-v2-dataset.cs -- "OldVersion\<app>.xapk"
```

```powershell
Get-ChildItem OldVersion\v2-dataset-*
```

From a folder of split APKs pulled with `adb`, pass the folder instead: `dotnet run tools/extract-v2-dataset.cs -- OldVersion/apks` (on Windows, `OldVersion\apks`).

Before committing anything, `git status` should not list `OldVersion/`.

## How it works

The app is .NET for Android (Avalonia UI). It has no `assets/` folder; its assemblies are packed in `lib/<abi>/libassembly-store.so`. That is an ELF file whose `payload` section is an `XABA` assembly store of LZ4-compressed `XALZ` blobs. The tool:

1. opens the package and finds the store, looking inside an `.xapk`'s split APKs and preferring arm64;
2. decompresses each assembly until it finds the one named `WarOrgan`;
3. writes its `WarOrgan.Assets.*.json` embedded resources, without the prefix.

`DataInfo.json` gives the dataset version and `FactionInfoData.json` the faction list and allies.

If the tool reports an unknown format, a newer app build may pack its assemblies differently.

## Format notes

v2 rosters have the same overall shape as ours, with these differences:

- `Dettachments` (sic) instead of `Detachments`.
- Units have a `Name`, but no `Id`, `DisplayName` or `Flags`.
- Factions are named "Imperial Agents" and "Tau Empire".
- Chapter files repeat every parent Space Marines unit.

Features v2 uses that most of our rosters don't yet:

- enhancement and wargear `DatasheetAdjustments` with `Target: LedUnitNames`
- `AttachedUnitInfo.MaxLeaders`
- `LeaderInfo.CanAttachAlongsideLeadersInfo`
- wargear options gated by a required detachment that add keywords
- unit `ArmyEffects`
