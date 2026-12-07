# PR #152 离线复验工件分卷

审核提交为 `fae4ed37c2a6d1eb07059c8f983100b840827a8c`。这 15 卷依原顺序还原 GitHub Artifact `16067209206` 的 ZIP 原始字节。前 14 卷各 128 MiB，第 15 卷为 112,151,406 字节。GitHub 为每卷提供独立下载。索引中的 `index.md` 和 `artifacts.json` 列出每卷的链接、工件 ID 和下载大小。[原工件](https://github.com/kaka597000/Football-Analysis/actions/runs/47838085024/artifacts/16067209206)

## 在独立审核环境还原

1. 让连接器分别获取本次 Actions 的 `pr152-fae4ed3-index` 和 `pr152-fae4ed3-part-01-of-15` 至 `pr152-fae4ed3-part-15-of-15`。
2. 解开索引到 `index/`，将 15 个分卷工件放在 `volumes/`。还原器可直接读取各卷的 GitHub ZIP；若连接器已经解开某卷，也可读取对应的 `.partNN`。每卷保留一份即可。
3. 从上述目录的父目录，在断网环境执行：

```sh
python3 index/restore.py --parts volumes --output pr152-original.zip
```

还原器逐卷核对编号、字节数及 SHA-256，完成后校验整个 ZIP。预期大小为 **1,991,199,598 字节**，预期 SHA-256 为：

```text
be0e68a5c3247f10ba05bdf8035a01e34936c22ff0ee55990a82f001a30f1dc7
```

## 启动原工件的复验入口

从相同的父目录，用 Linux x86-64 解压并运行原工件：

```sh
unzip -q pr152-original.zip -d pr152-offline
cd pr152-offline
sha256sum --quiet -c SHA256SUMS
sh kit/run-offline.sh ../pr152-review
```

复验结果位于 `../pr152-review/evidence/`。原工件内保留完整的固定源码和数据、随包运行时以及上一次研发验证回执。
