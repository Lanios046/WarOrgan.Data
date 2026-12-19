using System.Text.Json.Serialization;
using WarOrgan.Model.Abstraction;

namespace WarOrgan.Model.Faction;

public class Stratagem : ISearchableModel
{
    public string Name { get; set; } = "Unknown";
    public string Category { get; set; } = "Unknown";
    public int CPCost { get; set; }

    // WarOrgan reads the turn colour from the "Phase" field in dataset archives.
    [JsonPropertyName("Phase")]
    public string PhaseStyle { get; set; } = "Unknown";

    // Retain the public accessors used by existing consumers of the shared model.
    [JsonIgnore]
    public string Phase
    {
        get => PhaseStyle;
        set => PhaseStyle = value;
    }

    public string When { get; set; } = "Unknown";
    public string? Target { get; set; }
    public string Effect { get; set; } = "Unknown";
    public string? Restrictions { get; set; }
    public List<StratagemOption>? Options { get; set; }
}
