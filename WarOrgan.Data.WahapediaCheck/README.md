# Wahapedia check

Compares WarOrgan rosters with Wahapedia's 11th Edition pages: step 3 of the source order in `FACTIONS.md`. It writes one Markdown report per roster, listing every difference it finds and which datasheets and detachments matched with none.

```bash
dotnet run --project WarOrgan.Data.WahapediaCheck -- --faction-slug genestealer-cults \
  --roster "WarOrgan.Data.BuildDataset/Assets/WH40K11e/Rosters/Genestealer Cults.json" \
  --roster "WarOrgan.Data.BuildDataset/Assets/WH40K11e/Rosters/Genestealer Cults Legends.json" \
  --out /tmp/wahapedia-check
```

`--faction-slug` is the Wahapedia URL name (`genestealer-cults`, `tyranids`, `astra-militarum`). A faction's datasheet page also lists the allied datasheets it can take, so the GSC page checks the Brood Brothers and Tyranid allies too. Draft rosters from `WarOrgan.Data.BsdataImport` can be checked before they are copied into the dataset.

Pages are downloaded once a day into a cache (system temp by default; `--cache` to choose, `--refresh` to download again). `--datasheets` and `--faction-page` accept local files. `--write-stratagems` adds missing stratagems from Wahapedia to matching detachment names in the roster and updates their category.

## Synchronize the full dataset

From the repository root, run `python tools/sync-wahapedia.py` to preview changes across all rosters, including Legends. Add `--details` to list individual unmatched records. Run `python tools/sync-wahapedia.py --apply` to validate the proposed dataset, update the JSON files and write the importable ZIP to the Release builder's Output directory. The script requires Python 3.9+ and the .NET SDK used by this repository.

The source is the [Wahapedia 11th edition data export](https://wahapedia.ru/wh40k11ed/the-rules/data-export/). The importer checks the export timestamp and looks up missing roster entries on the faction's datasheet index and individual pages. Published unit and equipment IDs, local FAQ additions, category metadata and configured detachment effects carry forward. Complex equipment options are also copied as readable rules. Review the reported exceptions before treating a roster as fully synchronized or publishing a release.

For an offline comparison use `--source-dir DIR` with the exported CSV files and Last_update.csv. Optional HTML supplements are named `<faction-id>.html` for the index and `<faction-id>@<datasheet-slug>.html` for individual pages.

## What it compares

- Statlines, base sizes and invulnerable saves.
- Weapon profiles and keywords.
- Core abilities and abilities, including word-level text differences (designer's notes are ignored).
- Model counts, unit size choices and starting wargear.
- Points for each unit size and unit copy.
- Leader and Support attachments, keywords and faction keywords.
- Detachments: DP cost, rules, enhancements (cost and text) and stratagems (CP, When, Target, Effect, Restrictions).
- Datasheets and detachments on Wahapedia that the roster does not have yet.

## Reading the report

Wahapedia is the source of truth, but not every note is a fault. Expected notes include:

- Deliberate dataset choices, such as Hybrid Metamorphs' bio-weapons, which follow Wahapedia's weapon table rather than its equipment line.
- Wahapedia typos, which appear as text differences.
- Core ability values the dataset leaves off, such as `Scouts 9"` held as `Scouts`.

Wargear options are not compared; check them by hand against the Wahapedia datasheet.
