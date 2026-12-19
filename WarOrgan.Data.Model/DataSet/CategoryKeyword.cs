using System.Text.Json.Serialization;

namespace WarOrgan.Model.DataSet;

public record CategoryKeyword(
    string Keyword, 
    string? CategoryDisplayName = null)
{
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingDefault)]
    public int Priority { get; init; }
}
