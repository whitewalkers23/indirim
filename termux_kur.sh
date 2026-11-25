#!/data/data/com.termux/files/usr/bin/bash
set -e

echo "===================================================="
echo "🚀 Telegram İndirim Çözücü Bot - Termux Kurulumu"
echo "===================================================="

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "[1/4] Termux paketleri güncelleniyor ve gerekli araçlar kuruluyor..."
pkg update -y
pkg install -y python tmux termux-api libexpat openssl

echo "[2/4] Termux Wake-Lock aktif ediliyor (7/24 arka plan çalışması için)..."
if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock || true
    echo "✔ Wake-lock etkinleştirildi."
else
    echo "⚠ termux-wake-lock bulunamadı, atlanıyor."
fi

echo "[3/4] Python kütüphaneleri kuruluyor..."
pip install -r requirements.txt

SESSION_NAME="indirim_bot"

echo "[4/4] Bot tmux oturumunda başlatılıyor..."
if tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
    echo "🔄 Mevcut '$SESSION_NAME' oturumu kapatılıp yeniden başlatılıyor..."
    tmux kill-session -t "$SESSION_NAME"
fi

# Bot kapansa bile 3 saniye sonra otomatik yeniden başlatan döngü ile tmux içinde çalıştır
tmux new-session -d -s "$SESSION_NAME" "cd \"$SCRIPT_DIR\" && while true; do python bot.py; echo 'Bot durdu, 3 sn sonra yeniden baslatiliyor...'; sleep 3; done"

echo "===================================================="
echo "✅ KURULUM TAMAMLANDI VE BOT ARKA PLANDA BAŞLATILDI!"
echo "----------------------------------------------------"
echo "📌 Logları canlı izlemek için:   tmux attach -t $SESSION_NAME"
echo "📌 İzlerken arka plana atmak:    Önce CTRL+B, sonra D tuşu"
echo "📌 Botu tamamen durdurmak için:  tmux kill-session -t $SESSION_NAME"
echo "===================================================="
