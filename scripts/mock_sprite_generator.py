import json
import math
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HEROES = {
    "spider-man": (186, 41, 43),
    "captain america": (46, 84, 170),
    "thor": (105, 111, 128),
    "iron man": (184, 42, 39),
    "batman": (43, 47, 58),
    "wonder woman": (180, 44, 59),
    "superman": (52, 96, 200),
    "hulk": (54, 142, 67),
}
ANIMALS = {
    "fox": (214, 117, 56),
    "bear": (121, 82, 57),
    "goat": (189, 186, 170),
    "raccoon": (111, 113, 123),
    "cat": (174, 126, 89),
    "owl": (138, 103, 68),
    "shark": (102, 150, 183),
    "crow": (64, 67, 75),
    "wolf": (125, 135, 145),
    "rabbit": (221, 204, 210),
}
PALETTES = {
    "autumn dusk": [(35, 32, 46), (78, 52, 73), (199, 117, 69), (226, 192, 117)],
    "cool neon": [(18, 24, 38), (58, 131, 168), (240, 96, 130), (245, 245, 245)],
    "forest muted": [(27, 39, 34), (72, 96, 76), (145, 162, 93), (210, 212, 181)],
}


def find_keyword(prompt, table, default):
    p = prompt.lower()
    for key in table:
        if key in p:
            return key
    return default


def lighten(color, amount=0.25):
    return tuple(min(255, int(c + (255 - c) * amount)) for c in color)


def mix(c1, c2, amount=0.5):
    return tuple(int(c1[i] * (1 - amount) + c2[i] * amount) for i in range(3))


def draw_sprite_frame(draw, hero, animal, palette, variant, frame_idx):
    bg0, bg1, accent0, accent1 = palette
    hero_color = HEROES.get(hero, accent0)
    animal_color = ANIMALS.get(animal, accent1)
    hero_color = mix(hero_color, accent0, 0.35)
    animal_color = mix(animal_color, accent1, 0.45)

    sway = int(round(math.sin((frame_idx / 4.0) * math.pi * 2) * (1.4 + variant)))
    blink = frame_idx == 2 and variant == 1
    base_y = 14 + sway

    # background
    draw.rectangle((0, 0, 31, 31), fill=bg0)
    draw.rounded_rectangle((2, 2, 29, 29), radius=6, fill=bg1)

    # cape / silhouette shadow
    draw.polygon([(7, base_y + 10), (16, base_y + 5), (25, base_y + 10), (22, 30), (10, 30)], fill=lighten(hero_color, 0.1))

    # body
    draw.rounded_rectangle((10, base_y + 10, 22, base_y + 23), radius=4, fill=hero_color)

    # head
    draw.ellipse((10, base_y + 2, 22, base_y + 14), fill=animal_color)

    # ears depend on animal
    if animal in {"fox", "cat", "wolf"}:
        draw.polygon([(11, base_y + 5), (13, base_y), (15, base_y + 6)], fill=animal_color)
        draw.polygon([(17, base_y + 6), (19, base_y), (21, base_y + 5)], fill=animal_color)
    elif animal == "bear":
        draw.ellipse((10, base_y + 1, 14, base_y + 5), fill=animal_color)
        draw.ellipse((18, base_y + 1, 22, base_y + 5), fill=animal_color)
    elif animal == "goat":
        draw.arc((9, base_y - 1, 15, base_y + 7), 200, 340, fill=accent1, width=1)
        draw.arc((17, base_y - 1, 23, base_y + 7), 200, 340, fill=accent1, width=1)
    elif animal == "owl":
        draw.polygon([(11, base_y + 2), (13, base_y), (15, base_y + 4)], fill=animal_color)
        draw.polygon([(17, base_y + 4), (19, base_y), (21, base_y + 2)], fill=animal_color)
    elif animal == "rabbit":
        draw.rounded_rectangle((11, base_y - 3, 13, base_y + 5), radius=1, fill=animal_color)
        draw.rounded_rectangle((19, base_y - 3, 21, base_y + 5), radius=1, fill=animal_color)

    # mask / face markings
    eye_color = accent1
    if hero == 'spider-man':
        draw.polygon([(11, base_y + 8), (14, base_y + 6), (14, base_y + 10)], fill=eye_color)
        draw.polygon([(21, base_y + 8), (18, base_y + 6), (18, base_y + 10)], fill=eye_color)
    elif hero == 'captain america':
        draw.text((14, base_y + 5), 'A', fill=eye_color, anchor='mm')
    elif hero == 'thor':
        draw.rectangle((13, base_y + 5, 19, base_y + 7), fill=eye_color)
    elif hero == 'iron man':
        draw.rectangle((12, base_y + 6, 20, base_y + 9), fill=eye_color)
    else:
        if blink:
            draw.line((12, base_y + 7, 14, base_y + 7), fill=eye_color, width=1)
            draw.line((18, base_y + 7, 20, base_y + 7), fill=eye_color, width=1)
        else:
            draw.rectangle((12, base_y + 7, 14, base_y + 9), fill=eye_color)
            draw.rectangle((18, base_y + 7, 20, base_y + 9), fill=eye_color)

    # chest accent
    draw.rectangle((14, base_y + 14, 18, base_y + 18), fill=accent1)

    # feet
    draw.rectangle((11, base_y + 22, 14, base_y + 24), fill=accent0)
    draw.rectangle((18, base_y + 22, 21, base_y + 24), fill=accent0)


def make_label(hero, animal):
    h = hero.replace('-', ' ').title() if hero else 'Hero'
    a = animal.title() if animal else 'Animal'
    return f"{h}\n{a}"


def main():
    payload = json.loads(sys.stdin.read())
    prompt = payload['prompt']
    style_lock = payload['styleLock']
    gif_path = Path(payload['gifPath'])
    thumb_path = Path(payload['thumbPath'])
    variant = int(payload.get('variant', 0))

    hero = find_keyword(prompt, HEROES, 'spider-man')
    animal = find_keyword(prompt, ANIMALS, 'fox')
    palette = PALETTES.get(style_lock.get('palette', ''), PALETTES['autumn dusk'])

    frames = []
    for i in range(4):
        base = Image.new('RGBA', (32, 32), palette[0] + (255,))
        draw = ImageDraw.Draw(base)
        draw_sprite_frame(draw, hero, animal, palette, variant, i)
        scaled = base.resize((256, 256), Image.Resampling.NEAREST)
        draw_big = ImageDraw.Draw(scaled)
        font = ImageFont.load_default()
        label = make_label(hero, animal)
        draw_big.rounded_rectangle((10, 196, 246, 246), radius=12, fill=(0, 0, 0, 120))
        draw_big.multiline_text((128, 205), label, fill=(255, 255, 255, 255), anchor='ma', font=font, spacing=2)
        frames.append(scaled.convert('P', palette=Image.Palette.ADAPTIVE, colors=32))

    gif_path.parent.mkdir(parents=True, exist_ok=True)
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(
        gif_path,
        save_all=True,
        append_images=frames[1:],
        duration=180,
        loop=0,
        optimize=False,
        disposal=2,
    )
    frames[0].save(thumb_path)


if __name__ == '__main__':
    main()
