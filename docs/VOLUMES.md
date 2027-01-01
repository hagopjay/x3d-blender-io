# Volumes

A density in Blender and an X3D `VolumeData` hold the same thing: numbers on a regular grid. The export and the import move those numbers without changing them.

## What is written

```xml
<Transform DEF="OB_Heat" ...>
  <VolumeData DEF="VO_Heat" dimensions="1.2 1.8 1.8">
    <MetadataSet containerField="metadata" name="x3d-blender-io.volume"> grid, factor, offset, background, voxel </MetadataSet>
    <OpacityMapVolumeStyle><PixelTexture containerField="transferFunction" image="256 1 4 ..."/></OpacityMapVolumeStyle>
    <ImageTexture3D containerField="voxels" url='"data:application/octet-stream;base64,<NRRD>"'/>
  </VolumeData>
</Transform>
```

- **Voxels.** An NRRD (gzip) with the grid's own numbers: `uint8` or `uint16` when they are whole, else `float`. A browser divides 16-bit and float voxels by 256 and keeps 8 bits, so a field from 0 to 1 would be invisible. The stored numbers are the data times a power of two (`factor`): exact in binary, and visible. `value = stored / factor + offset`; the offset is 0 unless the grid has negative values.
- **Place.** The box is the smallest one holding every voxel that differs from the background. X3D centres a volume on its node, so the box's centre is in the Transform.
- **Look.** 256 colours with opacity, evaluated from the material as a function of the density. X_ITE stacks 400 planes through the box's diagonal and applies opacity per plane, so the table holds `1 - exp(-extinction * diagonal / 399)`. The picture is unlit; X_ITE blends display colours, Cycles linear light, so the two are alike but not equal.

## What is read

`VolumeData` with no style or an `OpacityMapVolumeStyle`, its voxels an NRRD inside the file or beside it, or a `PixelTexture3D` (read as 0 to 1). The result is a mesh object whose geometry nodes fill a named grid from an attribute, so the `.blend` needs no `.vdb` beside it. Anything else is carried as text and written back unchanged, as before.

## Limits

- Blender 5.1 or later. An older Blender keeps the old behaviour: the file's VolumeData is carried and written back as it was.
- One scalar grid per object: `density` first, or the one named in the object's `x3d_volume_grid` property. Others are reported.
- Above 2^24 voxels, blocks are averaged and the report says so.
- Overlapping volumes are blended one after the other in a browser, not mixed along the ray.
- The XSD for X3D 4.0 has no containerField for a transfer function; X3DUOM 4.0 and X_ITE use `transferFunction`. That one rule fails in schema validation.
