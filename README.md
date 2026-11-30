# 音效星云 SFX Nebula

把 REAPER Media Explorer 里的音效素材画成一张可以缩放的星图，停靠在 REAPER 里，用来浏览、搜索、试听，再插入工程。

![音效星云](docs/screenshot.png)

[English](#english)

## 功能

- **星图浏览**：按素材库、文件夹和文件名自动聚成星团。滚轮缩放，拖拽平移，双击星团进入。
- **搜索**：关键词搜索，加上语义检索（[granite-embedding-311m-multilingual](https://huggingface.co/ibm-granite/granite-embedding-311m-multilingual-r2)）。可以直接输入中文找英文文件名，也能找到意思相近、用词不同的素材。可以按素材库和时长筛选，搜索历史和保存的搜索都会记住。
- **找相似**：选中一个素材，找名字相近或者听起来像的素材。听起来像用的是 [LAION CLAP](https://huggingface.co/laion/clap-htsat-unfused) 的声音向量。名字和声音各占多少，用一个滑块调。
- **试听**：底部播放条显示波形，单击定位，拖动选一段，插入时只插选中的部分。↑↓ 切换上一个/下一个并试听。
- **插入 REAPER**：插到选中轨道的光标位置，或者新建一条轨道。
- **收藏和最近插入**：按文件路径记录，重建索引后不会丢。

## 怎么工作

- `reaper/SFX_Nebula.lua`：REAPER 里的启动脚本。它在后台起一个本地 Python 服务，用 ReaWebAPI 扩展把页面放进 REAPER 的停靠窗口，插入素材时直接调用 ReaScript。
- `serve.py`：本地服务，只监听 127.0.0.1。负责读 Media Explorer 数据库（`MediaDB\*.ReaperFileList`）、排布星图、语义检索和找相似。
- `web/`：页面。
- 关掉星云窗口约 10 秒后，后台服务自动退出。

## 需要

- Windows 和 REAPER。Media Explorer 里要先扫描过素材库。
- Python 3.9 或更新版本。
- 建议装 REAPER 扩展 ReaWebAPI。没装时页面在系统浏览器里打开，插入要靠 [reapy](https://github.com/RomeoDespres/reapy)。

## 安装

1. 下载或克隆这个仓库，放到任意目录。

2. 装 Python 依赖：

   ```powershell
   # 先装 CPU 版 torch，避免 pip 默认拉几个 GB 的 CUDA 版
   python -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu
   python -m pip install -r requirements.txt
   ```

   只有 numpy 是必需的。其余缺了的话，星云照样能打开，对应功能停用，侧栏底部「路径、依赖与重建」里会列出缺什么、要运行什么命令。

3. 在 REAPER 里打开 Actions → Show action list → New action → Load ReaScript，选 `reaper/SFX_Nebula.lua`，然后运行它。

4. 第一次运行时，项目目录里会生成 `config.json`。如果 REAPER 资源目录不是 `D:\Reaper`，在侧栏底部「路径、依赖与重建」里改，或者直接改 `config.json`。

## 第一次打开会做什么

- 从 Media Explorer 数据库生成素材索引（`data/sfx.db`）和星图布局。素材多时要几分钟。
- 在后台算语义向量。第一次要下载模型，约 1.2 GB。29 万个文件在一台普通台式机上算了约 80 分钟，算完前关键词搜索照常能用。
- 声音向量不会自动开始算，要在「路径、依赖与重建」里点「开始计算声音向量」。它在后台低优先级运行，可以随时暂停，下次接着算。29 万个文件在 CPU 上约 13～14 小时。没算完时，按声音找相似只在已算好的文件里找。

以后在 REAPER 里更新了素材库，下次打开星云会自动重建索引和星图。语义向量和声音向量只给新增和改动的文件补算。

## 模型下载地址

模型默认从 huggingface.co 下载。国内网络可以在「路径、依赖与重建」里把「模型下载地址」改成 `https://hf-mirror.com`。

## 许可证

[MIT](LICENSE)。用到的模型不在仓库里，运行时从 Hugging Face 下载，许可证见各自的模型页。

---

## English

SFX Nebula draws the sound effects in your REAPER Media Explorer databases as a zoomable star map, docked inside REAPER. You can browse, search, preview and insert from it.

**Features**

- Star map grouped by library, folder and file name.
- Keyword search plus multilingual semantic search (granite-embedding-311m-multilingual). You can search English file names in Chinese.
- Find similar by name, by sound (LAION CLAP audio embeddings), or a mix of both set with a slider.
- Waveform preview with time selection. Only the selected part is inserted.
- Insert at the edit cursor on the selected track, or on a new track.
- Favorites, insert history, search history and saved searches.

**How it works.** `reaper/SFX_Nebula.lua` starts a local Python server (`serve.py`, bound to 127.0.0.1) and opens the page in a REAPER dockable window through the ReaWebAPI extension. Inserts go straight through ReaScript. Without ReaWebAPI the page opens in your browser and inserting uses reapy.

**Requirements.** Windows, REAPER with scanned Media Explorer databases, Python 3.9+. ReaWebAPI is recommended.

**Install**

```powershell
python -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu
python -m pip install -r requirements.txt
```

Then load `reaper/SFX_Nebula.lua` as a ReaScript action and run it. A `config.json` is created on first run. Set your REAPER resource path there or in the side panel under 路径、依赖与重建 (paths, dependencies and rebuild).

Only numpy is required. Missing optional packages disable the matching feature, and the side panel shows the exact pip command to fix it.

On first launch the server builds the file index and star map, then computes semantic vectors in the background. The model download is about 1.2 GB, and 290k files took about 80 minutes on a desktop CPU. Audio vectors are started by hand from the side panel. They run at low priority, can be paused and resumed, and take about 13–14 hours for 290k files on a CPU.

The UI is in Chinese.

**License.** MIT. The models are not part of this repository. They are downloaded from Hugging Face at runtime, and their licenses are on their model pages.
