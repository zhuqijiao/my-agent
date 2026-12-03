import os

D = os.path.join(os.environ["TEMP"], "messy")
os.makedirs(D, exist_ok=True)

files = [
    "会议记录.txt", "周报.txt", "读书笔记.md", "项目计划.md",
    "readme.md", "utils.py", "config.py", "test_calc.py",
    "settings.json", "data.json", "users.csv",
    "截图1.png", "截图2.png", "头像.jpg",
    "备份.zip", "笔记.docx", "演示.pptx", "报表.xlsx",
    "log.txt", "notes.txt",
]

for name in files:
    with open(os.path.join(D, name), "w", encoding="utf-8") as f:
        f.write(f"这是 {name} 的内容\n")

print(f"已创建 {len(files)} 个文件到 {D}")
print("目录内容：", sorted(os.listdir(D)))
