using WarOrgan.Model.DataSet;
using WarOrgan.Model.Faction;

namespace WarOrgan.Data.BuildDataset.Utils;

public static class AssetUtils
{
    public static DatasetBuildModel CreateDatasetBuildModel(this DataSetInfo datasetInfo, string assetsFolder)
    {
        var dataSetDefinitionFilePath = Path.Combine(assetsFolder, DataSetDefinition.FileName);

        if (!DataSetValidation.IsValidDataSetId(datasetInfo.Id))
            throw new Exception($"Invalid dataset ID: {datasetInfo.Id}");

        if (IoUtils.LoadRequiredFile<DataSetDefinition>(dataSetDefinitionFilePath) is not { } definition)
            throw new FileNotFoundException($"Failed to find data set definition at \"{dataSetDefinitionFilePath}\"");

        return new(datasetInfo, definition, new(), new());
    }

    public static DatasetBuildModel AddRosters(
        this DatasetBuildModel dataset,
        string rostersFolder,
        Func<FactionRoster, string>? nameOverride = null)
    {
        var rosters = Directory.GetFiles(rostersFolder, "*.json")
            .Order(StringComparer.Ordinal)
            .Select(path => new { FileName = Path.GetFileName(path), Roster = IoUtils.LoadRequiredFile<FactionRoster>(path) })
            .Where(item => item.Roster != null)
            .Select(item => new FactionRosterEntry(item.Roster!, nameOverride ?? (_ => item.FileName)))
            .ToList();

        dataset.Rosters.AddRange(rosters);
        return dataset;
    }

    // The client takes the first matching keyword from the dataset-wide list.
    public static DatasetBuildModel ApplyFactionCategories(this DatasetBuildModel dataset)
    {
        var exported = new List<CategoryKeyword>();
        foreach (var faction in dataset.Definition.Factions)
        {
            if (faction.CategoryKeywords is not { } rules)
                continue;

            var ordered = rules.OrderByDescending(rule => rule.Priority).ToList();
            var markers = rules.ToDictionary(rule => rule.Keyword, rule =>
                new CategoryKeyword($"Roster category: {faction.Name} / {rule.Keyword}",
                    rule.CategoryDisplayName ?? rule.Keyword));
            var used = new HashSet<string>();
            foreach (var entry in dataset.Rosters.Where(entry => entry.Roster.Name == faction.Name))
            {
                foreach (var unit in entry.Roster.Units)
                {
                    var keywords = unit.Keywords.Concat(
                        unit.UnitComposition.ModelCompositions.SelectMany(model => model.Keywords))
                        .ToHashSet(StringComparer.Ordinal);
                    var matches = ordered.Where(rule => keywords.Contains(rule.Keyword)).Take(2).ToArray();
                    if (matches.Length == 0)
                        throw new InvalidOperationException($"Missing category for {faction.Name}.{unit.Id}");
                    var category = matches[0];
                    if (matches.Length == 2 && category.Priority == matches[1].Priority)
                        throw new InvalidOperationException($"Ambiguous category for {faction.Name}.{unit.Id}: {category.Keyword}, {matches[1].Keyword}");
                    unit.Keywords.Add(markers[category.Keyword].Keyword);
                    used.Add(category.Keyword);
                }
            }

            exported.AddRange(ordered.Where(rule => used.Contains(rule.Keyword))
                .Select(rule => markers[rule.Keyword]));
            faction.CategoryKeywords = null;
        }

        dataset.Definition.CategoryKeywords.InsertRange(0, exported);
        return dataset;
    }

    /// <summary>
    /// Save all the things and compress into a .zip
    /// </summary>
    public static DatasetBuildModel PublishToZipArchive(this DatasetBuildModel dataset, string outputFolderPath)
    {
        using var _ = IoUtils.CreateTemporaryDirectory("WarOrgan-dataset-", out var buildFolder);

        dataset.Info.Save(buildFolder);
        dataset.Definition.Save(buildFolder);
        foreach (var item in dataset.Rosters)
            item.Save(buildFolder);

        foreach (var file in dataset.AdditionalFiles)
        {
            if (File.Exists(file))
                File.Copy(file, Path.Combine(buildFolder, Path.GetFileName(file)));
            else LoggingBuffer.Error($"Failed to find additional file \"{file}\"");
        }

        var dataSetZipFilePath = Path.Combine(outputFolderPath, $"{dataset.Info.Id}.zip");
        IoUtils.CreateJsonZip(buildFolder, dataSetZipFilePath);
        LoggingBuffer.Info($"Finished creating {dataset.Info.Id} dataset, version {dataset.Info.Version}: \"{dataSetZipFilePath}\"");

        return dataset;
    }

    public static DatasetBuildModel IncludeReadme(this DatasetBuildModel dataset, string assetsFolder)
    {
        return dataset.WithAdditionalFiles(Path.Combine(assetsFolder, "README.md"));
    }

    public static DatasetBuildModel WithAdditionalFiles(this DatasetBuildModel dataset, params string[] files)
    {
        dataset.AdditionalFiles.AddRange(files);
        return dataset;
    }
}
