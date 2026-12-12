from PIL import Image

src = r"C:\Users\Administrator\AppData\Local\Temp\hclaw_logo.png"
im = Image.open(src).convert("RGBA").resize((1024, 1024), Image.LANCZOS)
im.save(r"hclaw\ui\assets\logo.png")  # 1024 母版
im.resize((256, 256), Image.LANCZOS).save(r"hclaw\ui\assets\logo-256.png")

icon = im.resize((256, 256), Image.LANCZOS)
icon.save(r"hclaw\ui\assets\hclaw.ico",
          sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("ok", im.size)
