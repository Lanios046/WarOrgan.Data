// Extract the WarOrgan v2 app's built-in dataset into OldVersion/ for local analysis.
//
// The v2 Android app is .NET for Android: its assemblies are packed in
// lib/<abi>/libassembly-store.so (an ELF file whose "payload" section is an XABA
// assembly store of LZ4-compressed "XALZ" blobs). The dataset is a set of
// "WarOrgan.Assets.<Faction>.json" embedded resources in the WarOrgan assembly.
//
// Usage (from the repository root):
//   dotnet run tools/extract-v2-dataset.cs -- <app.xapk | split .apk | folder of .apk files> [--out OldVersion]
//
// Writes <out>/v2-dataset-<version>/<Faction>.json. The output belongs to the app's
// author: keep it local and never commit it (OldVersion/ is gitignored).

using System.IO.Compression;
using System.Reflection.Metadata;
using System.Reflection.PortableExecutable;
using System.Text;
using System.Text.Json;

const string ResourcePrefix = "WarOrgan.Assets.";

var positional = new List<string>();
var outDir = "OldVersion";
for (var i = 0; i < args.Length; i++)
{
    if (args[i] == "--out" && i + 1 < args.Length) outDir = args[++i];
    else positional.Add(args[i]);
}
if (positional.Count != 1)
{
    Console.Error.WriteLine("Usage: dotnet run tools/extract-v2-dataset.cs -- <app.xapk | split .apk | folder of .apk files> [--out OldVersion]");
    return 2;
}

if (!File.Exists(positional[0]) && !Directory.Exists(positional[0]))
{
    Console.Error.WriteLine($"Not found: {positional[0]}");
    return 1;
}

var store = FindAssemblyStore(positional[0]);
if (store == null)
{
    Console.Error.WriteLine("No lib/<abi>/libassembly-store.so found. Use the .xapk or the architecture split APK (for example config.arm64_v8a.apk).");
    return 1;
}
Console.WriteLine($"Assembly store: {store.Value.Source} ({store.Value.Bytes.Length:N0} bytes)");

var payload = ElfSection(store.Value.Bytes, "payload");
if (payload == null || payload.Length < 4 || Encoding.ASCII.GetString(payload, 0, 4) != "XABA")
{
    Console.Error.WriteLine("The assembly store has no XABA payload section; this app build uses a format the tool doesn't know.");
    return 1;
}

byte[]? warOrgan = null;
var assemblies = 0;
foreach (var image in Assemblies(payload))
{
    assemblies++;
    if (AssemblyName(image) == "WarOrgan") { warOrgan = image; break; }
}
if (warOrgan == null)
{
    Console.Error.WriteLine($"Read {assemblies} assemblies but none is named WarOrgan.");
    return 1;
}

var resources = Resources(warOrgan).Where(r => r.Name.StartsWith(ResourcePrefix) && r.Name.EndsWith(".json")).ToList();
if (resources.Count == 0)
{
    Console.Error.WriteLine("The WarOrgan assembly has no WarOrgan.Assets.*.json resources.");
    return 1;
}

var version = "unknown";
var info = resources.FirstOrDefault(r => r.Name == ResourcePrefix + "DataInfo.json");
if (info.Data != null)
{
    using var doc = JsonDocument.Parse(StripBom(info.Data));
    if (doc.RootElement.TryGetProperty("Version", out var v)) version = v.GetString() ?? version;
}

var target = Path.Combine(outDir, $"v2-dataset-{version}");
Directory.CreateDirectory(target);
foreach (var (name, data) in resources)
    File.WriteAllBytes(Path.Combine(target, name[ResourcePrefix.Length..]), data);
Console.WriteLine($"Wrote {resources.Count} files (dataset {version}) to {target}");
return 0;

static (string Source, byte[] Bytes)? FindAssemblyStore(string path)
{
    if (Directory.Exists(path))
    {
        foreach (var file in Directory.EnumerateFiles(path, "*.apk").Order())
            if (FindAssemblyStore(file) is { } found) return found;
        return null;
    }
    using var zip = ZipFile.OpenRead(path);
    return FindInZip(zip, Path.GetFileName(path));
}

static (string Source, byte[] Bytes)? FindInZip(ZipArchive zip, string label)
{
    foreach (var entry in zip.Entries)
        if (entry.FullName.StartsWith("lib/") && entry.Name == "libassembly-store.so")
            return ($"{label}!{entry.FullName}", ReadEntry(entry));
    // An .xapk holds the split APKs; prefer arm64, then any other architecture split.
    foreach (var entry in zip.Entries.Where(e => e.Name.EndsWith(".apk")).OrderBy(e => e.Name.Contains("arm64") ? 0 : 1))
    {
        using var inner = new ZipArchive(new MemoryStream(ReadEntry(entry)));
        if (FindInZip(inner, $"{label}!{entry.FullName}") is { } found) return found;
    }
    return null;
}

static byte[] ReadEntry(ZipArchiveEntry entry)
{
    using var stream = entry.Open();
    var buffer = new MemoryStream();
    stream.CopyTo(buffer);
    return buffer.ToArray();
}

static byte[]? ElfSection(byte[] elf, string wanted)
{
    if (elf.Length < 64 || elf[0] != 0x7F || elf[1] != 'E' || elf[4] != 2) return null; // ELF64 only
    var shoff = (long)BitConverter.ToUInt64(elf, 0x28);
    int shentsize = BitConverter.ToUInt16(elf, 0x3A), shnum = BitConverter.ToUInt16(elf, 0x3C), shstrndx = BitConverter.ToUInt16(elf, 0x3E);
    long Header(int i) => shoff + (long)i * shentsize;
    var strtab = (long)BitConverter.ToUInt64(elf, (int)Header(shstrndx) + 0x18);
    for (var i = 0; i < shnum; i++)
    {
        var h = (int)Header(i);
        var nameOffset = (int)(strtab + BitConverter.ToUInt32(elf, h));
        var end = Array.IndexOf(elf, (byte)0, nameOffset);
        if (Encoding.ASCII.GetString(elf, nameOffset, end - nameOffset) != wanted) continue;
        var offset = (long)BitConverter.ToUInt64(elf, h + 0x18);
        var size = (long)BitConverter.ToUInt64(elf, h + 0x20);
        return elf.AsSpan((int)offset, (int)size).ToArray();
    }
    return null;
}

// Every compressed assembly starts "XALZ", descriptor index (uint32), uncompressed size (uint32),
// then an LZ4 block. Matches inside compressed data are rejected by the PE ("MZ") check.
static IEnumerable<byte[]> Assemblies(byte[] payload)
{
    var magic = "XALZ"u8.ToArray();
    for (var at = payload.AsSpan().IndexOf(magic); at >= 0;)
    {
        var size = BitConverter.ToInt32(payload, at + 8);
        byte[]? image = null;
        if (size is > 0 and < 256 * 1024 * 1024)
        {
            try { image = Lz4Block(payload, at + 12, size); } catch (Exception) { }
        }
        if (image is [(byte)'M', (byte)'Z', ..]) yield return image;
        var next = payload.AsSpan(at + 4).IndexOf(magic);
        at = next < 0 ? -1 : at + 4 + next;
    }
}

static byte[] Lz4Block(byte[] src, int pos, int outputSize)
{
    var dst = new byte[outputSize];
    var d = 0;
    while (d < outputSize)
    {
        var token = src[pos++];
        var literals = token >> 4;
        if (literals == 15) { byte b; do { b = src[pos++]; literals += b; } while (b == 255); }
        Buffer.BlockCopy(src, pos, dst, d, literals);
        pos += literals; d += literals;
        if (d >= outputSize) break;
        var offset = src[pos] | src[pos + 1] << 8;
        pos += 2;
        var match = (token & 15) + 4;
        if ((token & 15) == 15) { byte b; do { b = src[pos++]; match += b; } while (b == 255); }
        if (offset == 0 || offset > d) throw new InvalidDataException("Bad LZ4 offset");
        for (var k = 0; k < match; k++, d++) dst[d] = dst[d - offset];
    }
    return dst;
}

static string? AssemblyName(byte[] image)
{
    try
    {
        using var pe = new PEReader(new MemoryStream(image));
        if (!pe.HasMetadata) return null;
        var md = pe.GetMetadataReader();
        return md.IsAssembly ? md.GetString(md.GetAssemblyDefinition().Name) : null;
    }
    catch (BadImageFormatException) { return null; }
}

static IEnumerable<(string Name, byte[] Data)> Resources(byte[] image)
{
    using var pe = new PEReader(new MemoryStream(image));
    var md = pe.GetMetadataReader();
    var directory = pe.PEHeaders.CorHeader!.ResourcesDirectory;
    if (!pe.PEHeaders.TryGetDirectoryOffset(directory, out var start)) yield break;
    foreach (var handle in md.ManifestResources)
    {
        var resource = md.GetManifestResource(handle);
        if (!resource.Implementation.IsNil) continue; // linked from another assembly
        var at = start + (int)resource.Offset;
        var length = BitConverter.ToInt32(image, at);
        yield return (md.GetString(resource.Name), image.AsSpan(at + 4, length).ToArray());
    }
}

static byte[] StripBom(byte[] data) => data is [0xEF, 0xBB, 0xBF, ..] ? data[3..] : data;
