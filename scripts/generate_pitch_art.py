"""Bake the static meshes and RGB textures used by the match venue."""

import argparse
import itertools
from pathlib import Path
import subprocess

import numpy as np
from PIL import Image, ImageDraw, ImageFont


OUT = Path(__file__).resolve().parents[1] / "assets" / "pitch"


def arena_appearance(source: Path):
    """Convert the pinned T2Appearance/Generated maps for Studio's PBR layers."""
    maps = source / "SurfaceMaps" / "4c1d8d327af347e585d9d7002364818a"
    t2 = OUT.parent / "t2"
    t2.mkdir(exist_ok=True)

    def convert(src, filters, dest):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vf", filters + ",format=rgb24",
                        "-frames:v", "1", dest], check=True)

    for part, width in (("Head", 512), ("Torso", 16)):
        scale = f"scale={width}:512:flags=area"
        convert(maps / f"T2_{part}Surface_BaseColor.png", scale, t2 / f"{part.lower()}.png")
        # Unity packs metallic in R and smoothness in A. ORM expects AO, roughness, metallic.
        convert(maps / f"T2_{part}Surface_MetallicSmoothness.png",
                scale + ",format=gbrap,geq=r='255':g='255-alpha(X,Y)':b='r(X,Y)':interpolation=nearest",
                t2 / f"{part.lower()}_orm.png")
    # The field already contributes green; neutralize the probe's grass cast on the shell.
    convert(source / "ArenaReflection.exr",
            "scale=768:128:flags=area,format=gbrp,"
            "colorchannelmixer=.35:.43:.08:0:.18:.61:.09:0:.17:.46:.32,"
            "lutrgb=r=val+6:g=val+7:b=val+9", OUT / "arena.png")


def turf():
    # One tile contains two opposite mowing passes. Directional grain stays
    # local to the tile; the material repeats it in metres across the field.
    rng = np.random.default_rng(1729)
    n = 512
    noise = rng.normal(size=(n, n))
    grain = (noise + np.roll(noise, 1, axis=0) + np.roll(noise, 2, axis=0)) * 2.4
    # A second, coarser scale keeps the turf legible in a wide shot.
    for distance in (1, 2, 4, 8):
        noise = (noise + np.roll(noise, distance, 0) + np.roll(noise, distance, 1)) / 2
    grain += noise * 2.2
    angle = 2 * np.pi * (np.arange(n) + .5) / n
    band = np.tanh(28 * np.sin(angle)) + .28 * np.tanh(28 * np.sin(angle[:, None]))
    rgb = [base + weight * band + grain for base, weight in ((49, 5), (115, 7), (77, 5))]
    return Image.fromarray(np.stack(rgb, axis=-1).clip(0, 255).astype("uint8"))


def surround():
    w, h = 2048, 1536
    image = Image.new("RGB", (w, h), "#222f37")
    draw = ImageDraw.Draw(image)
    # These insets match the turf's footprint on the apron (72% x 70%).
    for x in range(0, w, 64):
        draw.line((x, 0, x, h), fill="#1c272f", width=2)
    for y in range(0, h, 64):
        draw.line((0, y, w, y), fill="#1c272f", width=2)
    draw.rounded_rectangle((140, 94, w-140, h-94), 155, fill="#344652")
    for i in (0, 38, 76):
        draw.rounded_rectangle((148+i, 104+i, w-148-i, h-104-i), 148-i,
                               outline="#6e8291", width=2)
    draw.rounded_rectangle((235, 191, w-235, h-191), 60, fill="#225149")
    for side in ("#2160bb", "#c03c41"):
        draw = ImageDraw.Draw(image)
        draw.rectangle((140, 392, 233, h-392), fill=side)
        for y in range(398, h-392, 26):
            draw.line((144, y, 229, y+19), fill="#dce8ea", width=3)
        for x in range(355, w-330, 85):
            draw.line((x, 104, x, 115), fill="#bbcdd3", width=3)
        draw.rectangle((380, 118, 814, 166), fill="#213343")
        draw.rectangle((380, 118, 396, 166), fill=side)
        draw.text((597, 141), "R O B O C U P", font=ImageFont.load_default(size=29),
                  fill="#f2f8fa", anchor="mm")
        draw.rectangle((w-814, 118, w-380, 166), fill="#c6ea76")
        draw.text((w-597, 141), "TOUCHLINE", font=ImageFont.load_default(size=34),
                  fill="#15212b", stroke_width=1, anchor="mm")
        image = image.transpose(Image.Transpose.ROTATE_180)
    return image


def goal_net():
    # A single open-front net, scaled to each field's goal dimensions in MJCF.
    rods = []
    for y in np.linspace(-1, 1, 19):
        rods.extend([((1, y, 0), (1, y, 1)), ((0, y, 1), (1, y, 1))])
    for z in np.linspace(0, 1, 10):
        rods.append(((1, -1, z), (1, 1, z)))
        for y in (-1, 1):
            rods.append(((0, y, z), (1, y, z)))
    for x in np.linspace(0, 1, 7)[1:-1]:
        rods.append(((x, -1, 1), (x, 1, 1)))
        for y in (-1, 1):
            rods.append(((x, y, 0), (x, y, 1)))
    # Three-sided cords have silhouettes from either side and no alpha sorting.
    with (OUT / "net.obj").open("w", encoding="ascii") as f:
        for i, (a, b) in enumerate(rods):
            axis = np.argmax(np.subtract(b, a))
            for end in (a, b):
                for angle in (0, 2*np.pi/3, 4*np.pi/3):
                    v = np.array(end, dtype=float)
                    v[(axis+1)%3] += .005*np.cos(angle)
                    v[(axis+2)%3] += .005*np.sin(angle)
                    f.write("v %.6f %.6f %.6f\n" % tuple(v))
            base = i*6+1
            for j in range(3):
                k = (j+1)%3
                f.write(f"f {base+j} {base+k} {base+k+3}\nf {base+j} {base+k+3} {base+j+3}\n")


def stand():
    # One stepped terrace and five rows of seats. Constant UVs at palette
    # swatch centres keep it a single shared mesh/material in Filament.
    swatches = ["#52616b", "#17252f", "#204458", "#327485", "#bdda62", "#d5e2de"]
    palette = Image.new("RGB", (32*len(swatches), 32))
    draw = ImageDraw.Draw(palette)
    for i, colour in enumerate(swatches):
        draw.rectangle((32*i, 0, 32*i+31, 31), fill=colour)
    palette.save(OUT / "seating.png")
    verts, faces = [], []

    def block(x, y, z, dx, dy, dz, colour):
        base = len(verts) + 1
        for low in (0, 1):
            for a, b in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
                verts.append((x+a*dx/2, y+b*dy/2, z+low*dz))
        for corners in ((3, 2, 1, 0), (4, 5, 6, 7), (0, 1, 5, 4),
                        (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)):
            faces.append("f " + " ".join(f"{base+j}/{colour+1}" for j in corners))

    block(0, 2.78, -.13, 8.55, .14, 2.87, 1)
    block(0, 2.77, 2.74, 8.55, .28, .065, 5)
    block(0, 2.7, 2.21, 8.55, .03, .12, 3)
    block(0, -.36, 0, 8.55, .09, .37, 1)
    block(0, -.36, .37, 8.55, .09, .025, 4)
    for i in range(-4, 5):
        block(i, -.41, .05, .9, .02, .27, 2 if i % 2 else 3)
    for row in range(5):
        y, height = row*.61, .19+row*.30
        block(0, y, -.12, 8.55, .61, height+.12, 0)
        block(0, y-.306, height-.07, 8.54, .015, .047, 1)
        for i in range(16):
            if i in (7, 8):
                continue
            x = (i-7.5)*.51
            color = (2, 2, 3, 3, 5, 3, 2, 2, 4, 3, 3)[(i+row) % 11]
            block(x, y, height+.015, .425, .37, .092, color)
            block(x, y+.16, height+.092, .425, .058, .23, color)
    with (OUT / "stand.obj").open("w", encoding="ascii") as f:
        f.writelines("v %.5f %.5f %.5f\n" % v for v in verts)
        for i in range(len(swatches)):
            f.write(f"vt {(i+.5)/len(swatches):.6f} 0.5\n")
        f.write("\n".join(faces)+"\n")


def football():
    # The twelve vertices and twenty face centres of an icosahedron give
    # seamless pentagonal and hexagonal panels on an equirectangular map.
    phi = (1 + np.sqrt(5)) / 2
    vertices = np.array([np.roll((0, a, b*phi), i)
                         for i in range(3) for a in (-1, 1) for b in (-1, 1)])
    faces = [vertices[[i, j, k]].sum(axis=0) for i, j, k in itertools.combinations(range(12), 3)
             if all(np.isclose(np.linalg.norm(vertices[a]-vertices[b]), 2)
                    for a, b in ((i, j), (j, k), (i, k)))]
    centres = np.vstack((vertices, faces))
    centres /= np.linalg.norm(centres, axis=1, keepdims=True)
    lat, lon = np.mgrid[0:256, 0:512]
    lat, lon = np.pi*((lat+.5)/256-.5), 2*np.pi*(lon+.5)/512
    p = np.stack((np.cos(lat)*np.cos(lon), np.cos(lat)*np.sin(lon), np.sin(lat)), axis=-1)
    scores = p @ centres.T
    scores[..., :12] -= .018
    dark = scores.argmax(axis=-1) < 12
    best = np.partition(scores, -2, axis=-1)[..., -2:]
    seam = np.clip(np.diff(best, axis=-1) / .009, 0, 1)
    rgb = np.where(dark[..., None], [29, 43, 54], [246, 239, 215])
    return Image.fromarray((rgb*(.67+.33*seam)).astype("uint8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arena-source", type=Path, help="also convert T2Appearance/Generated (requires ffmpeg)")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    if args.arena_source:
        arena_appearance(args.arena_source)
    for name, make in (("turf", turf), ("surround", surround), ("football", football)):
        make().save(OUT / f"{name}.png", optimize=True)
    goal_net()
    stand()
