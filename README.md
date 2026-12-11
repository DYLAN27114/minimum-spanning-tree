# 資料結構與演算法作業展示

此網站將六項課堂作業整理成可直接操作的靜態網頁，適合使用 GitHub Pages 發布。進入 `index.html` 後，選擇作業卡片開始操作。

## 作業頁面

| 作業 | 網頁 | 主要內容 |
|---|---|---|
| 10/2 排隊系統 | `queue.html` | FIFO 入列、叫號、清空與等待順序 |
| 10/2 二元樹 | `binary-tree.html` | 二元搜尋樹插入、搜尋、中序／前序／後序 |
| 10/16 堆積排序 | `heap-sort.html` | 建立最大堆積、逐次取出最大值、比較氣泡排序複雜度 |
| 10/16 雜湊表 | `hash-table.html` | 除留餘數法 `key mod 7`、鏈結串列碰撞、插入／查詢／刪除 |
| 10/16 BFS/DFS | `bfs-dfs.html` | 六個頂點、六個起點的 BFS 與 DFS 實測 |
| 11/6 最小生成樹 | `minimum-spanning-tree.html` | A–F、九條邊、Kruskal 逐步示範、最小總成本 13 |

網站另保留 `shortest-path.html` 最短路徑示範。所有互動都在瀏覽器端執行，不需伺服器或外部套件。

## LINE 餐廳訂位系統

同一儲存庫也包含 LINE 訂位 Webhook 與管理後台。部署方式請參考 [`LINE-DEPLOY.md`](./LINE-DEPLOY.md)，候補／提醒／查詢功能的資料結構說明與 T01–T19 實測紀錄則分別整理在 [`資料結構分析.md`](./資料結構分析.md) 和 [`測試報告.md`](./測試報告.md)。測試報告中的實際結果與截圖必須由本人連接 LINE 和後台操作後補上；單元測試不等於 LINE 實測。餐廳系統需要 Render 等可執行 Python 的服務；GitHub Pages 僅負責上方靜態作業頁面。

## GitHub Pages

在 GitHub 儲存庫設定中開啟 **Settings → Pages**，選擇 `Deploy from a branch`、`main` 分支和 `/ (root)` 資料夾。發布後，作業入口網址為：

`https://DYLAN27114.github.io/minimum-spanning-tree/`

若使用不同的 GitHub 帳號或儲存庫名稱，請相應調整網址。
