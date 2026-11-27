# 部署 LINE 餐廳訂位助理

這個服務透過 LINE Messaging API 接收訂位訊息，以 SQLite 保存待補資料與已確認訂位，並提供後台查看資料及傳送 Email 通知。LINE 憑證和 SMTP 密碼只應設定在 Render 環境變數，不要提交到 GitHub。

## 部署到 Render

1. 將本專案中的 `app.py`、`line-assistant.html` 與 `render.yaml` 推送到 GitHub。
2. 在 Render 建立 Blueprint，選擇該 GitHub 儲存庫並套用 `render.yaml`。
3. 在 Render 安全地填入 `LINE_CHANNEL_SECRET` 和 `LINE_CHANNEL_ACCESS_TOKEN`。可設定 `ADMIN_PASSWORD` 保護後台；設定 SMTP_HOST、SMTP_PORT、SMTP_USERNAME、SMTP_PASSWORD 和 SMTP_FROM 啟用 Email。
4. 等服務部署完成後，複製 Render 服務網址，在 LINE Developers Console 將 Webhook URL 設為 `https://你的服務網址/webhook`，按下 Verify，並啟用 Use webhook。
5. LINE 官方帳號需要允許使用者傳送訊息。可選擇在 Render 設定 `LINE_ADD_FRIEND_URL`，值為官方帳號的加入好友網址，讓作業說明頁顯示加入按鈕。
6. 開啟 Render 網址確認訂位說明頁；`/health` 應回傳 `{"status":"ok"}`。`/admin` 可查看訂位並傳送 Email。

`render.yaml` 使用 Render 付費 Web Service（`0.5c-512mb`）與 1 GB persistent disk，讓 SQLite 資料在重新部署後保留。Render 服務與磁碟可能會產生費用；部署前請先在 Render 確認目前價格。GitHub Pages 只能託管靜態頁面，不能代替 LINE Webhook 後端。

## LINE 訂位格式

```text
日期：2026-12-01
時間：18:30
人數：2
Email：guest@example.com
```

營業時間為 17:00 至 20:00；最多每筆預約 4 人；餐廳提供 6 張雙人桌與 6 張四人桌。欄位可以分次傳送，助理會列出尚缺欄位。資料完整且有適合桌位時會回覆預約成功並保存訂位。

## 本機測試

使用 Python 3.10 或更新版本執行：

```text
python -m unittest -v
```

啟動服務前需在本機環境安全地設定 `LINE_CHANNEL_SECRET` 與 `LINE_CHANNEL_ACCESS_TOKEN`；不要將真實值寫入程式、測試或版本控制。
