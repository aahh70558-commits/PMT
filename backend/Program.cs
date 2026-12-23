using System.Text.Json;
using UndertaleModLib;
using UndertaleModLib.Models;

static void Reply(object value) => Console.WriteLine(JsonSerializer.Serialize(value));
static UndertaleData ReadData(string path)
{
    if (!File.Exists(path)) throw new FileNotFoundException("Input GameMaker file was not found.", path);
    using var input = File.OpenRead(path);
    return UndertaleIO.Read(input);
}
static void SaveData(UndertaleData data, string input, string output)
{
    var source = Path.GetFullPath(input);
    var destination = Path.GetFullPath(output);
    if (source == destination) throw new InvalidOperationException("Output must not overwrite the original data.win.");
    Directory.CreateDirectory(Path.GetDirectoryName(destination)!);
    var temporary = destination + ".pmt-tmp";
    try
    {
        using (var stream = File.Create(temporary)) UndertaleIO.Write(stream, data);
        using (var check = File.OpenRead(temporary))
        {
            Span<byte> header = stackalloc byte[4];
            if (check.Read(header) != 4 || System.Text.Encoding.ASCII.GetString(header) != "FORM")
                throw new InvalidDataException("UMT serialization did not produce a FORM file.");
        }
        File.Move(temporary, destination, true);
    }
    finally { if (File.Exists(temporary)) File.Delete(temporary); }
}

try
{
    var a = args.ToList();
    if (a.Count == 0) throw new ArgumentException("Missing backend operation.");
    var op = a[0];
    if (op == "list-sprites")
    {
        if (a.Count != 2) throw new ArgumentException("Usage: list-sprites data.win");
        using var data = ReadData(a[1]);
        Reply(new { ok = true, sprites = data.Sprites.Select((s, i) => new {
            index = i, name = s.Name?.Content ?? "", width = s.Width, height = s.Height,
            originX = s.OriginX, originY = s.OriginY, frameCount = s.Textures.Count,
            special = s.IsSpecialType, spine = s.IsSpineSprite, swf = s.IsYYSWFSprite
        }).ToArray() });
    }
    else if (op == "edit-sprite" || op == "add-sprite")
    {
        if (a.Count != 8) throw new ArgumentException($"Usage: {op} input output name width height originX originY");
        var input = a[1]; var output = a[2]; var name = a[3];
        var width = uint.Parse(a[4]); var height = uint.Parse(a[5]);
        var originX = int.Parse(a[6]); var originY = int.Parse(a[7]);
        if (width == 0 || height == 0 || width > 32768 || height > 32768)
            throw new ArgumentOutOfRangeException("width/height", "Sprite dimensions must be between 1 and 32768.");
        using var data = ReadData(input);
        var sprite = data.Sprites.FirstOrDefault(s => s.Name?.Content == name);
        if (op == "add-sprite")
        {
            if (sprite is not null) throw new InvalidOperationException($"Sprite '{name}' already exists.");
            sprite = new UndertaleSprite { Name = new UndertaleString(name) };
            data.Sprites.Add(sprite);
        }
        else if (sprite is null) throw new KeyNotFoundException($"Sprite '{name}' was not found.");
        if (sprite.IsSpecialType || sprite.IsSpineSprite || sprite.IsYYSWFSprite)
            throw new NotSupportedException("Special Spine/SWF sprite variants are protected from this operation.");
        sprite.Width = width; sprite.Height = height;
        sprite.OriginX = originX; sprite.OriginY = originY;
        SaveData(data, input, output);
        Reply(new { ok = true, operation = op, name, width, height, originX, originY,
            frameCount = sprite.Textures.Count,
            note = sprite.Textures.Count == 0 ? "Metadata resource only; no image frames were imported." : "Existing frame references preserved." });
    }
    else if (op == "delete-sprite")
    {
        if (a.Count != 4) throw new ArgumentException("Usage: delete-sprite input output name");
        var input = a[1]; var output = a[2]; var name = a[3];
        using var data = ReadData(input);
        var sprite = data.Sprites.FirstOrDefault(s => s.Name?.Content == name)
            ?? throw new KeyNotFoundException($"Sprite '{name}' was not found.");
        var users = data.GameObjects.Where(o => o.Sprite == sprite).Select(o => o.Name?.Content ?? "<unnamed>").ToArray();
        if (users.Length > 0)
            throw new InvalidOperationException("Sprite is still assigned to object(s): " + string.Join(", ", users) + ". Reassign them first.");
        if (sprite.IsSpecialType || sprite.IsSpineSprite || sprite.IsYYSWFSprite)
            throw new NotSupportedException("Special Spine/SWF sprite variants are protected from deletion.");
        data.Sprites.Remove(sprite);
        SaveData(data, input, output);
        Reply(new { ok = true, operation = op, name });
    }
    else if (op == "assign-sprite")
    {
        if (a.Count != 5) throw new ArgumentException("Usage: assign-sprite input output objectName spriteName");
        var input = a[1]; var output = a[2]; var objectName = a[3]; var spriteName = a[4];
        using var data = ReadData(input);
        var obj = data.GameObjects.FirstOrDefault(o => o.Name?.Content == objectName)
            ?? throw new KeyNotFoundException($"Object '{objectName}' was not found.");
        UndertaleSprite? sprite = null;
        if (spriteName != "<none>")
            sprite = data.Sprites.FirstOrDefault(s => s.Name?.Content == spriteName)
                ?? throw new KeyNotFoundException($"Sprite '{spriteName}' was not found.");
        obj.Sprite = sprite;
        SaveData(data, input, output);
        Reply(new { ok = true, operation = op, objectName, spriteName });
    }
    else throw new ArgumentException($"Unknown operation: {op}");
}
catch (Exception ex)
{
    Reply(new { ok = false, error = ex.GetType().Name + ": " + ex.Message });
    Environment.ExitCode = 1;
}
