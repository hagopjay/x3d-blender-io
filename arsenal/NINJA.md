# bpy ninja techniques

Every line is a function in `x3d_arsenal`, and `tests/` holds the number that would show it failing.

| Technique | Function |
| --- | --- |
| Each ink vertex carries its moment of drawing as a texture coordinate. One two-pixel texture slides along, so a thousand strokes animate for the price of one. | `strokes.ink` |
| Geometry Nodes as a calculator: numpy points in, any field out. | `ninja.ask` |
| LOD distances from the measured surface error, in screen pixels. | `ninja.lods` |
| Rays from every face decide what an eye outside can ever see; the rest is deleted. | `ninja.peel` |
| Many objects and materials baked into one mesh, one material, one draw call. | `ninja.one_draw` |
| One signed distance grid per part, then a union: a pile of parts becomes one closed skin. | `ninja.fuse` |
| Voronoi pieces cut from the solid with nothing lost, handed to Bullet, written as interpolators. | `ninja.shatter`, `ninja.fall`, `motion.rigid` |
| A live link that reports only the X3D fields that really changed. | `ninja.Link` |
| Work in a scene and leave no data-block behind, even after an error. | `ninja.clean_room` |
| The closest camera that holds every corner, as a Viewpoint. | `ninja.frame` |
| Quadriflow at 1000 units, then scaled back, because it refuses edges under 0.1 mm. | `body.retopo` |
| Colour, metal and roughness baked through an Emission shader; a diffuse bake turns metal black. | `light.bake_material` |

## Techniques from the film set

| Technique | Function |
| --- | --- |
| Two worlds in one place. Ray visibility hides one from mirrors and the other from the camera, light linking keeps their lamps apart, and a ballroom's mirror shows it fifty years younger. | `stage.two_worlds` |
| The same mirror in X3D with no render to texture: the other world, scaled by -1 through the glass, seen through a hole in the wall. | `stage.reflected` |
| Motion driven by the beat number, not the frame number. The band drags, the dancers drag with it. | `rhythm.beat_at`, `dance.play` |
| Dust in a spotlight, cut exactly against each cone after the render, from the depth pass. | `develop.beams` |
| Lens blur after the render, where only what is itself out of focus may spread, so nothing bleeds from the subject. | `develop.bokeh` |
| Each frame borrows from its neighbours along the optical flow and trusts them where they agree. Four samples a pixel stop shimmering. | `develop.calm` |
| A directory as a lock, a rename as a commit. Four workers share a render with nothing between them but a folder. | `farm.work` |
| One report of a song drives lamps in Blender and materials in X3D, so film and live scene flash together. | `rhythm.keyframe`, `beat.pulse` |
| One film in one MovieTexture, cut into any number of screens by texture coordinates, in one draw call. | `stage.wall` |
| A node graph split into plain arithmetic whose text is valid WGSL and valid JavaScript at once. Random graphs hunt for disagreement with Blender. | `gpu.compile_tree` |
| Two keys a thousandth of a frame apart: an interpolator that cuts. | `stage.cameras` |
| Skinning written as the HAnim standard has it and checked, point by point, against Blender's armature. | `dance.humanoid` |
| A shape hashed as whole tenths of a millimetre survives IFC, X3D, a 32-bit browser and the way home. | `bim.fingerprint` |

## What the films taught

Each of these was rendered at least once before anybody noticed. `critic` looks for the first, the third, the fourth and the flashes.

- A loop of steps can hop sideways where it joins. It is one frame long and a contact sheet never shows it. `critic.seam` measures it and
  `dance.Clip.mended` spreads it out.
- A skirt solved across a cut faces the old way when the dancer has turned. Solve each shot on its own, with a run-up that starts from
  legs drawn together, or a knee begins outside the cloth and stays there.
- A thigh can leave a skirt while every distance looks right. Ask whether the leg is inside the ring (`cloth.escaped`), not how far it is.
- When a shot starts on the same beat as a scene, a camera that asks "who is on stage now" one frame early follows the wrong person.
- A few samples a pixel, rows of small bulbs and a denoiser make worms. The light tree removes them for a fifth more time
  (`farm.fast(many_lights=True)`).
- Sequins that are pure metal turn brown in a dark room, because metal shows only what surrounds it. Mix in some plain colour.
- Denoise in linear light with albedo and normals, before any grading. Afterwards it is too late.
- A flash is a pair of changes over a quarter of the picture. Three in a second is the limit for people with photosensitive epilepsy, and a
  chorus with strobes passes it easily. `critic.film` counts them.

## Traps in 5.3

- Grease Pencil lines and fills live on the stroke now: `hide_stroke` and `fill_id`. `MaterialGPencilStyle.show_stroke` and `show_fill` still
  exist and are ignored.
- `mesh.materials.clear()` sends every face to slot 0. Assign `mesh.materials[i]` instead.
- The Line Art modifier moves lines off their edge unless `stroke_depth_offset` is 0.
- A bending quad may be cut along its other diagonal a frame later. Compare polygons, not loop triangles.
- `SDFGridBoolean` has one multi-input for a union, named "Grid 2". What is linked to "Grid 1" is ignored.
- Keep the evaluated `GeometrySet` in a variable while you read from it, or its attributes vanish under you.
- `World.use_nodes` and `Material.use_nodes` go away in Blender 6.0.
- Audaspace's WAV writer fails on some lengths. The standard library's `wave` does not.
- `mesh.is_updated_geometry` tells the truth about an edit. The object says yes for a new colour as well.
- A Mesh Cache modifier keeps an absolute path until the file is saved. Pack the caches beside the `.blend` and make the paths relative after saving.
- `image_settings.file_format` refuses multilayer EXR until `media_type` is `MULTI_LAYER_IMAGE`.
- An object made this moment has no `pose` until the view layer has been updated.
- `pose_bone.location` is in the bone's own axes. `dance.play` turns the hips' path into them.
- A noise node whose Vector input is unlinked uses the point's own position, not zero.
