# 知乎文章 2.0.1 素材说明

- `我把一人公司的账做成财税工作站-知乎文章-2.0.1.docx`：可直接上传或复制到知乎编辑器的 Word 正文。
- `知乎标题图-2.0.1.png`：Word 外独立封面图，1600×900，适合知乎文章头图上传。
- `知乎文章-2.0.1.md`：正文源稿。

## 正文图片

- `assets/dream2-cover-raw.png`：Dream2 `gpt-image-2` 生成的封面无字原图。
- `assets/dream2-event-ledger.png`：事件账本主视觉。
- `assets/dream2-platform-commerce.png`：平台电商与内容创作者资金流主视觉。
- `assets/dream2-developer-studio.png`：二次开发主视觉。
- `assets/chart-01-传统财务软件对比.png`：传统财务软件与本工具工作范式对比。
- `assets/chart-02-业务自动化流水线.png`：六站自动化链路。
- `assets/chart-03-真实验收成绩单.png`：2.0.1 真实业务验收指标。

## Dream2 角色设定

四张人物图统一使用同一位成年虚构角色：20 多岁中国女性、黑框矩形眼镜、深青色西装、成熟御姐气质、长卷发、时尚编辑级半写实数字插画风格。封面背景左侧保留深色负空间，由脚本叠加中文标题。

重新生成：

```powershell
python scripts/build_zhihu_article.py
```

Dream2 接口地址为 `https://api.dreamto.ai/v1`，模型为 `gpt-image-2`，API Key 仅从本机 `Desktop/APIKey/dream2.txt` 读取，不进入仓库。
