using WarOrgan.Data.BuildDataset.Utils;
using WarOrgan.Data.BuildDataset.Validation;
using WarOrgan.Model.DataSet;

var defaultDatasetId = "Lanios-WH40K11e";
var defaultVersion = new Version(1, 6, 9, 0);
var defaultBuildDirectory = AppContext.BaseDirectory;

var datasetInfo = new DataSetInfo(
    Id: defaultDatasetId,
    Version: defaultVersion,
    DataSetFormatVersion: DataSetInfo.CurrentDataSetFormatVersion,
    PublishDate: DateTime.UtcNow);

// Setup paths
var assetsFolder = Path.Combine(AppContext.BaseDirectory, "Assets", "WH40K11e").EnsureDirectoryExists();
var outputFolder = Path.Combine(AppContext.BaseDirectory, "Output").EnsureDirectoryExists();
var rostersFolder = Path.Combine(assetsFolder, "Rosters").EnsureDirectoryExists();

try
{
    datasetInfo
        .CreateDatasetBuildModel(assetsFolder)
        .AddRosters(rostersFolder)
        .NormalizeRuleText()
        .IncludeReadme(assetsFolder)
        .UseDatasheetCategories("Aeldari")
        .Validate()
        .PublishToZipArchive(outputFolder);
}
catch (Exception ex)
{
    LoggingBuffer.Error($"Dataset build failed: {ex.Message}");
}

var exitCode = LoggingBuffer.ErrorCount == 0 ? 0 : 1;
LoggingBuffer.Print(waitForInput: false);
return exitCode;
