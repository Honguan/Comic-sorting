# 佇列錯誤碼與原因

這些錯誤碼是 Comic sorting 自己的分類，不是服務端或 Codex 原本的錯誤碼。畫面只顯示分類的原因，不顯示代碼。要看原始錯誤、檔案路徑、HTTP 狀態、程序結束碼和日誌位置，在主佇列或歷史紀錄雙擊該章節。

## 怎麼分類

- 只有失敗、已停止、未執行（前面的工作失敗）、完成但有異常這四種狀態會顯示分類。等待、執行中、完成的列是空白。
- 找不到明確原因時顯示 `UNKNOWN_ERROR`，原始訊息照樣保留。外部服務、作業系統和第三方套件的錯誤沒辦法事先全部列出。BT 沒有回報錯誤、只是一直在等的情況，也不會被當成某種已知錯誤。
- 分類看的是最具體的原因。INFO、DEBUG、WARNING 紀錄和 traceback 裡的程式碼行會被略過，避免把建議文字或其他被取消的請求當成原因。同時有多個明確問題時，顯示優先的那一個，全部原始訊息都留在詳情裡。
- `cancelled` 代表主佇列停了（使用者按停止，或歷史紀錄存不進去）。不會因為翻譯器日誌裡出現「stopped by user」就判斷成使用者停止。
- 429 可能是頻率限制，也可能是額度或支出上限，要看更具體的訊息才分得出來。只有狀態碼時顯示 `HTTP_429`。參考 [OpenAI Docs：Error codes](https://developers.openai.com/api/docs/guides/error-codes)。
- Codex 的失敗事件可能帶有原因和上游 HTTP 狀態，但 BallonsTranslator 不一定把這些欄位寫進日誌。沒寫進去的代碼，本工具不會自己補上。參考 [OpenAI Docs：App Server errors](https://learn.chatgpt.com/docs/app-server#errors)。
- 一項失敗後，其他資料夾照常繼續；同一個資料夾後面的匯出和清理會被擋下，顯示「未執行」。
- 設定和歷史存的是原始錯誤，顯示時才分類。重試只會清掉那一列的舊錯誤。

## 錯誤碼對照

| 錯誤碼 | 顯示原因 |
|---|---|
| `LLM_CAPACITY` | 模型服務暫時滿載 |
| `LLM_QUOTA` | 帳號額度、餘額或支出上限不足 |
| `LLM_AUTH` | 登入已失效或 API 金鑰無效／未設定 |
| `LLM_MODEL` | 模型未設定、不存在或不可用 |
| `LLM_CONFIG` | 服務網址或請求設定無效 |
| `LLM_CONTEXT` | 輸入超過模型上下文上限 |
| `LLM_OUTPUT_LIMIT` | 模型輸出達到 Token 上限 |
| `LLM_REFUSAL` | 服務拒絕處理此內容 |
| `CODEX_START` | Codex 執行檔不存在或無法啟動 |
| `CODEX_INTERACTIVE` | Codex 要求互動操作，無法自動繼續 |
| `CODEX_PROTOCOL` | Codex 回應格式或通訊協定異常 |
| `CODEX_EXIT` | Codex 子程序提前結束 |
| `REQUEST_TIMEOUT` | 等待服務回應逾時 |
| `NETWORK_ERROR` | 網路、代理伺服器或 TLS 連線失敗 |
| `LLM_RATE_LIMIT` | 請求頻率過高，服務已限流 |
| `LLM_PERMISSION` | 服務拒絕存取，帳號或地區權限不足 |
| `GPU_MEMORY` | GPU 顯示記憶體不足 |
| `SYSTEM_MEMORY` | 系統記憶體不足 |
| `ENV_DEPENDENCY` | Python 套件或 DLL 載入失敗 |
| `IMAGE_READ` | 圖片損壞、格式不支援或無法讀取 |
| `DISK_FULL` | 磁碟空間不足 |
| `FILE_LOCKED` | 檔案正在被其他程式使用 |
| `FILE_PERMISSION` | 檔案存取權限不足 |
| `FILE_MISSING` | 檔案或資料夾不存在 |
| `PATH_TOO_LONG` | 檔案路徑超過系統限制 |
| `MEMORY_SUMMARY` | 翻譯摘要記憶整理失敗 |
| `LLM_RESPONSE` | 模型回覆格式、翻譯數量或內容不符合要求 |
| `DETECT_FAILED` | 文字偵測模組執行失敗 |
| `OCR_FAILED` | OCR 模組執行失敗 |
| `INPAINT_FAILED` | 修補模組執行失敗 |
| `PROCESS_CRASH` | 翻譯程序異常終止（BallonsTranslator 本身當掉；同一章會自動重試一次，再失敗才記為失敗） |
| `BT_INSTALL` | BallonsTranslator 安裝路徑或 Python 無效 |
| `JSON_INVALID` | 設定檔或專案 JSON 無法讀取 |
| `MANGA_MISSING` | 漫畫資料夾不存在 |
| `NO_IMAGES` | 資料夾內沒有可處理的圖片 |
| `SOURCE_DUPLICATE` | 來源有同名不同副檔名的圖片（如 `01.jpg` 與 `01.png`）；翻譯前即停止，請刪除重複檔後重試 |
| `SOURCE_BROKEN` | 來源圖片是 0 位元組空檔，或其實是 HTML 網頁（下載失敗留下的）；翻譯前即停止，請重新下載該章 |
| `PAGE_RANGE` | 翻譯頁數範圍無效或頁面已不存在 |
| `NO_STAGE` | 未啟用任何處理階段 |
| `RESULT_INCOMPLETE` | 翻譯結果不完整，已略過後續動作 |
| `WEBP_NAME_CONFLICT` | 轉成 WebP 時同一頁有多個檔案（如 result 內的 `01.jpg` 與 `01.png`），檔名會撞在一起；請刪除舊格式檔案或關閉「轉成 WebP」後重新匯出 |
| `EXPORT_PATH` | 匯出路徑未設定、互相包含或已被其他來源使用 |
| `CBZ_INVALID` | CBZ 壓縮檔驗證失敗 |
| `UNSAFE_PATH` | 操作路徑或符號連結不符合限制 |
| `HTTP_429` | 服務回報 429；需查看原始訊息確認頻率或額度限制 |
| `HTTP_4XX` | 服務拒絕請求，請查看原始 HTTP 錯誤 |
| `HTTP_5XX` | 遠端服務或閘道發生錯誤 |
| `REQUEST_INVALID` | 請求參數無效或不受支援 |
| `BT_VERSION` | BallonsTranslator 版本不支援此功能 |
| `PIPELINE_STOPPED` | 翻譯流程提前停止，未回報更明確原因 |
| `PROCESS_EXIT` | 翻譯程序以非零代碼結束 |
| `RUN_INCOMPLETE` | 翻譯程序未完成所有階段 |
| `BT_STALLED` | BallonsTranslator 處理章節時 5 分鐘沒有任何輸出（卡住），已中止該程序；會自動重開 BallonsTranslator 再試一次，仍卡住才標為失敗，佇列繼續下一章 |
| `QUEUE_BLOCKED` | 同一資料夾的前置工作失敗，已略過此項 |
| `RUN_INTERRUPTED` | 上次執行中斷，需確認成果後重試 |
| `USER_CANCELLED` | 使用者或主佇列要求停止 |
| `UNKNOWN_ERROR` | 未能分類的錯誤，請查看原始訊息 |
| `RUN_WARNING` | 流程完成但有異常，請查看原始訊息 |

## 排查方向

- 模型滿載或服務 5xx：稍後重試；日誌本身不能證明一定是平行數造成。
- 額度／權限／登入：先確認帳號與服務設定，持續重試不能補足額度。
- 限流／逾時／連線：核對原始服務回覆、等待時間與網路；不自行替換模型或自動增加請求。
- 壞圖：查看詳情中的頁面檔案；副檔名為 JPG 不代表內容一定是圖片。
- 本機檔案、記憶體、Python：依具體錯誤檢查空間、權限、檔案占用或所選執行環境。
- 結果／CBZ 不完整：先確認來源與已保存成果，再決定是否重試；不以舊成果存在視為本次一定成功。

分類規則由 `queue_errors.py` 統一管理。新增外部錯誤格式時，先取得原始診斷與回歸案例，再新增規則，避免只憑數字或漫畫文字誤分類。
