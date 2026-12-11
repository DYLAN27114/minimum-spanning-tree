# 部署 LINE 餐廳訂位助理

這個服務透過 LINE Messaging API 接收訂位訊息，以 SQLite 保存待補資料與已確認訂位，並提供後台查看資料及傳送 Email 通知。LINE 憑證和 SMTP 密碼只應設定在 Render 環境變數，不要提交到 GitHub。

## 部署到 Render

1. 將本專案中的 `app.py`、`line-assistant.html` 與 `render.yaml` 推送到 GitHub。
2. 在 Render 建立 Blueprint，選擇該 GitHub 儲存庫並套用 `render.yaml`。
3. 在 Render 安全地填入 `LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN` 和 `ADMIN_PASSWORD`。未設定管理密碼時，後台會拒絕存取。設定 `SMTP_HOST`、`SMTP_PORT`、`SMTP_USERNAME`、`SMTP_PASSWORD` 和 `SMTP_FROM` 啟用 Email。
4. 等服務部署完成後，複製 Render 服務網址，在 LINE Developers Console 將 Webhook URL 設為 `https://你的服務網址/webhook`，按下 Verify，並啟用 Use webhook。
5. LINE 官方帳號需要允許使用者傳送訊息。可選擇在 Render 設定 `LINE_ADD_FRIEND_URL`，值為官方帳號的加入好友網址，讓作業說明頁顯示加入按鈕。
6. 開啟 Render 網址確認訂位說明頁；`/health` 應回傳 `{"status":"ok"}`。使用管理密碼開啟 `/admin`，選擇日期查看當天訂位並傳送 Email。

`render.yaml` 使用 Render 免費 Web Service，不需建立付費磁碟。這是作業展示設定：免費服務閒置時會休眠，SQLite 存在臨時檔案系統，重新部署或重新啟動後訂位資料可能消失；不適合正式營運。若要長期保存資料，需改用付費持久磁碟或外部資料庫。GitHub Pages 只能託管靜態頁面，不能代替 LINE Webhook 後端。

## LINE 訂位格式

```text
日期：2026-12-01
姓名：測試01
電話：0900-000-001
日期：2026-12-24
時間：18:00
人數：2
Email：p01@example.test
```

營業時段為 11:30–14:30、17:00–20:00，每桌用餐 90 分鐘，因此最晚入座時間為 13:00、18:30。最多每筆預約 4 人；餐廳提供 6 張雙人桌與 6 張四人桌，依人數配置桌型。欄位可以分次傳送，助理會列出尚缺欄位；客滿時可登記候補。候補確認、電話查詢、重複訂位確認、模擬時間提醒等延伸功能可依作業測試腳本操作。資料完整且有適合桌位時會回覆預約成功並保存訂位。

後台可透過日期選擇器切換查詢日期；訂位資料依選定日期顯示。Email 通知由後台逐筆手動傳送。`line-assistant.html` 的聊天內容只是流程示意，不是 LINE 實際操作紀錄；作業截圖請在已部署的 LINE 官方帳號對話及 `/admin` 後台實際操作後擷取。

## 本機測試

使用 Python 3.10 或更新版本執行：

```text
python -m unittest -v
```

啟動服務前需在本機環境安全地設定 `LINE_CHANNEL_SECRET` 與 `LINE_CHANNEL_ACCESS_TOKEN`；不要將真實值寫入程式、測試或版本控制。
