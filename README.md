# Connect Control

Aplikasi Windows native berbasis Python untuk menggerakkan mouse, keyboard, dan shared clipboard antar perangkat di jaringan Wi-Fi lokal (tanpa server/VPS) — lengkap dengan deteksi multi-monitor penuh dan GUI visual *drag & snap*.

## Download (Tanpa Install Python)

Unduh file **`ConnectControl.exe`** siap pakai dari halaman [GitHub Releases](https://github.com/FiePaw/connect-control/releases/latest), lalu jalankan langsung di PC Master maupun PC Client Windows.

## Fitur Utama

- **Tanpa Server / VPS (LAN Wi-Fi):** Auto-discovery via UDP Broadcast (`54545`) + opsi input IP manual.
- **Multi-Monitor Aware + Per-Monitor DPI V2:** Otomatis mendeteksi semua monitor di Master maupun Client (termasuk monitor koordinat negatif, resolusi campuran, dan hot-plug `WM_DISPLAYCHANGE`).
- **Visual Drag & Snap Canvas:** Seret susunan monitor Client ke kiri, kanan, atas, atau bawah Master secara visual dengan *magnetic edge snap* dan indikator kursor real-time.
- **Low-Latency Encrypted Protocol:** Pergerakan mouse via UDP (`54547`) dengan drop paket telat, klik/keyboard/clipboard via TCP (`54546`, `TCP_NODELAY`), seluruhnya terenkripsi **AES-256-GCM** berbasis Pairing PIN 6-digit.
- **Precision Touchpad & Scroll Controls:** Dukungan penuh scroll dua jari Windows Precision Touchpad, slider sensitivitas scroll (`0.2x` – `4.0x`) dengan akumulasi pecahan, serta toggle **Reverse / Natural Scroll** real-time.
- **Multi-Key Shortcut Isolation:** Capture Shield mengisolasi fokus Master dan menaikkan prioritas hook saat mode Remote aktif agar kombinasi 3+ tombol (seperti `Ctrl+Shift+Esc`, `Win+Shift+S`, dll.) dieksekusi di Client, bukan Master.
- **Extended Windows (Interaktif & View-Only di Client):** Seret *titlebar* jendela aplikasi di Master melewati tepi layar ke arah Client (atau tekan **`Ctrl + Alt + W`**) untuk memindahkannya sementara ke layar Client (~20 FPS, terenkripsi AES-256-GCM, 0 bandwidth saat layar diam). Client dapat langsung **mengklik, scroll, dan mengetik** ke aplikasi Master (toggle **`CONTROL: ON` ↔ `VIEW ONLY`** di viewer atau kunci *View-Only* dari Master). Tarik balik melewati tepi, klik **`↩ Return to Master`** / tombol **Recall**, atau tekan **`Ctrl + Alt + Shift + W`** untuk mengembalikan jendela ke Master.
- **Audio Output Master → Client (WASAPI + UDP Terenkripsi):** Pilih sumber audio di Master (**`Off`**, **`Extended Windows Only`** per-aplikasi yang sedang tampil di Client via Windows Process Loopback, atau **`All Master Audio`** seluruh sistem), 48 kHz 16-bit stereo PCM *low-latency* dengan *silence suppression* (0 KB/s saat hening) serta kontrol *mute* dan *volume* lokal (`0–100%`) di Client.
- **Shared Clipboard (Teks & Gambar):** Event-driven (`WM_CLIPBOARDUPDATE`) dengan anti-loop hash SHA-256.
- **Safety First:** Stuck-Key Guard (melepas semua tombol saat fokus berpindah/putus) + Emergency Failsafe Hotkey **`Ctrl + Alt + Esc`** untuk mengembalikan kendali ke Master kapan saja.

## Cara Menjalankan

### Opsi 1: Menggunakan `ConnectControl.exe` (Direkomendasikan)

1. **Di PC Utama (Master):**
   - Jalankan `ConnectControl.exe`.
   - Pastikan mode **Master (Host)** terpilih, catat **Pairing PIN** 6-digit, lalu klik **Start Master**.
2. **Di PC Kedua / Lainnya (Client):**
   - Jalankan `ConnectControl.exe`, pilih mode **Client (Target)**, samakan **Pairing PIN** dengan Master, lalu klik **Start Client**.
   - Client otomatis menemukan Master di Wi-Fi yang sama (atau ketik IP Master secara manual jika router memblokir UDP broadcast).
3. **Atur Posisi Layar:**
   - Di GUI Master, semua monitor milik Client akan langsung muncul sesuai jumlah display aslinya.
   - Seret blok Client untuk menyelaraskan posisinya dengan layar Master. Layout tersimpan otomatis di `config.json` di folder yang sama dengan aplikasi.

### Opsi 2: Dari Source Code Python

```bat
git clone https://github.com/FiePaw/connect-control.git
cd connect-control
pip install -r requirements.txt
run.bat
```

### Build `.exe` Sendiri

```bat
pip install pyinstaller
build_exe.bat
```

Hasil build tersedia di `dist\ConnectControl.exe`.

### Rilis Otomatis (GitHub Actions)

Repository ini dilengkapi workflow `.github/workflows/release.yml` yang otomatis menjalankan `pytest`, mem-build `ConnectControl.exe` (beserta file checksum `.sha256`), dan memublikasikannya ke GitHub Releases setiap kali Anda mendorong tag `v*`:

```bat
git tag v1.0.1
git push origin v1.0.1
```

> **Catatan Windows Firewall & Admin:** Saat pertama kali dijalankan, izinkan akses di **Private Network** pada prompt Windows Firewall (port `54545–54547`). Jika perlu mengontrol jendela *Administrator* (seperti Task Manager) di Client atau saat Master sedang membuka aplikasi elevated, jalankan aplikasi *Run as Administrator* (atau gunakan `run_admin.bat`).
