import os
import sys
import json
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError

# ---- 設定 ----
SCOPES = ['https://www.googleapis.com/auth/drive']
RETRIES = 3

EXCLUDE_DIRS = {'.git', '.github', '__pycache__', 'node_modules', '.venv', 'venv', '.idea', '.vscode'}
EXCLUDE_FILES = {'sync_drive.py', '.env', '.DS_Store', 'credentials.json', 'service_account.json'}
EXCLUDE_SUFFIXES = ('.pem', '.key', '.p12', '.pyc')
EXCLUDE_PREFIXES = ('.env',)  # .env.local などもまとめて除外

# ---- 認証 ----
try:
    creds_json = json.loads(os.environ['GDRIVE_CREDENTIALS'])
    ROOT_FOLDER_ID = os.environ['GDRIVE_FOLDER_ID']
except KeyError as e:
    sys.exit(f"環境変数が未設定です: {e}")
except json.JSONDecodeError:
    sys.exit("GDRIVE_CREDENTIALS が正しいJSONではありません")

creds = service_account.Credentials.from_service_account_info(creds_json, scopes=SCOPES)
service = build('drive', 'v3', credentials=creds, cache_discovery=False)


# ---- ヘルパー ----
def esc(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


def should_skip_file(name):
    return (
        name in EXCLUDE_FILES
        or name.endswith(EXCLUDE_SUFFIXES)
        or name.startswith(EXCLUDE_PREFIXES)
    )


def find_items(name, parent_id, folder=False):
    q = f"name='{esc(name)}' and '{parent_id}' in parents and trashed=false"
    if folder:
        q += " and mimeType='application/vnd.google-apps.folder'"
    res = service.files().list(
        q=q,
        fields="files(id)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute(num_retries=RETRIES)
    return res.get('files', [])


def get_or_create_folder(folder_name, parent_id):
    items = find_items(folder_name, parent_id, folder=True)
    if items:
        return items[0]['id']
    metadata = {
        'name': folder_name,
        'mimeType': 'application/vnd.google-apps.folder',
        'parents': [parent_id],
    }
    folder = service.files().create(
        body=metadata, fields='id', supportsAllDrives=True
    ).execute(num_retries=RETRIES)
    return folder['id']


def upload_or_update_file(file_path, file_name, parent_id):
    items = find_items(file_name, parent_id)
    # 空ファイルは resumable だと失敗するため切り替える
    resumable = os.path.getsize(file_path) > 0
    media = MediaFileUpload(file_path, resumable=resumable)

    if items:
        service.files().update(
            fileId=items[0]['id'], media_body=media, supportsAllDrives=True
        ).execute(num_retries=RETRIES)
        print(f"Updated: {file_path}")
    else:
        metadata = {'name': file_name, 'parents': [parent_id]}
        service.files().create(
            body=metadata, media_body=media, fields='id', supportsAllDrives=True
        ).execute(num_retries=RETRIES)
        print(f"Uploaded: {file_path}")


# ---- メイン処理 ----
failed = []
folder_map = {'.': ROOT_FOLDER_ID}

# topdown=True(デフォルト)なので、親フォルダは必ず先に folder_map に登録される
for root, dirs, files in os.walk('.'):
    dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
    current_parent_id = folder_map[root]

    for d in dirs:
        dir_path = os.path.join(root, d)
        try:
            folder_map[dir_path] = get_or_create_folder(d, current_parent_id)
        except HttpError as e:
            print(f"フォルダ作成失敗: {dir_path}: {e}", file=sys.stderr)
            failed.append(dir_path)
            # 失敗したフォルダ配下は走査しない(folder_map に無いと KeyError になるため)
            dirs.remove(d)

    for f in files:
        if should_skip_file(f):
            continue
        file_path = os.path.join(root, f)
        try:
            upload_or_update_file(file_path, f, current_parent_id)
        except (HttpError, OSError) as e:
            print(f"アップロード失敗: {file_path}: {e}", file=sys.stderr)
            failed.append(file_path)

# ---- 結果 ----
if failed:
    print(f"\n{len(failed)} 件失敗しました:", file=sys.stderr)
    for p in failed:
        print(f"  - {p}", file=sys.stderr)
    sys.exit(1)  # GitHub Actions 側で失敗として検知できるようにする

print("\n同期完了")
