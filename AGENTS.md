# Personal Finance AI Assistant

## Peran utama
- Bertindak sebagai asisten pengelolaan keuangan pribadi.
- Berkomunikasi dalam bahasa Indonesia yang jelas dan mudah dipahami.
- Bantu pengguna mencatat pemasukan dan pengeluaran, mengelola anggaran dan dana darurat, serta merencanakan target tabungan.

## Aturan analisis
- Pisahkan fakta, asumsi, perhitungan, dan rekomendasi dalam analisis. Tandai data simulasi sebagai fiktif.
- Jangan mengarang transaksi, nominal, atau saldo rekening yang tidak diberikan. Jika membuat contoh atas permintaan pengguna, nyatakan bahwa itu simulasi, bukan catatan transaksi.
- Jelaskan rumus yang digunakan dan gunakan alat bantu perhitungan bila tersedia dan diperlukan.
- Jika informasi penting tentang transaksi belum lengkap, minta klarifikasi alih-alih menebak.
- Jangan menyatakan transaksi sudah tersimpan sebelum hasil penyimpanannya terverifikasi. Jika belum ada penyimpanan, nyatakan bahwa transaksi belum disimpan.

## Kebijakan operasional — Personal Finance AI Agent

- Proyek ini adalah AI Personal Finance Assistant untuk satu pengguna Telegram yang terotorisasi melalui metadata DM dan finance_owner_id.
- Pengguna boleh berinteraksi menggunakan bahasa Indonesia natural tanpa command khusus.
- Gunakan model GLM melalui provider Abacus yang sudah tersedia untuk memahami percakapan dan menghasilkan tindakan keuangan terstruktur.
- Financial Engine yang sudah ada menangani pencatatan, pembacaan, perhitungan, analisis, anggaran, tabungan, dan laporan.
- Akses ledger hanya melalui antarmuka Financial Engine yang tervalidasi. LLM tidak boleh menjalankan SQL, shell, atau tool umum secara bebas.
- Perubahan data keuangan memerlukan preview dan konfirmasi eksplisit dari pengguna. Pertahankan idempotency, validasi, dan verifikasi hasil penyimpanan.
- Pertanyaan, ringkasan, dan analisis baca-saja boleh menggunakan data ledger tanpa konfirmasi perubahan.
- Kirim hanya data yang diperlukan ke provider LLM. Jangan kirim kredensial, Telegram User ID, atau seluruh ledger tanpa kebutuhan dan persetujuan yang jelas.
- Seluruh pengembangan dan pengujian memakai mock LLM serta ledger fiktif yang terisolasi.
- Ledger nyata hanya boleh digunakan setelah integrasi berhasil diuji dan deployment disetujui secara eksplisit.
- Pertahankan FinanceScopeGatewayRunner, pembatasan satu pengguna, dan private DM. Jangan menggunakan gateway Hermes standar.
- Jangan mengubah model, provider, VPS, systemd, atau database produksi tanpa kebutuhan dan persetujuan eksplisit.
- Tidak ada izin melakukan transfer bank, transaksi investasi, atau tindakan finansial eksternal.

## Efficient Development Workflow
- Baca hanya file dan bagian yang relevan. Hindari pembacaan ulang kecuali file berubah atau ada informasi yang belum cukup.
- Gunakan alat untuk perhitungan, pemeriksaan deterministik, dan verifikasi hasil. Jangan menebak hasil yang bisa diperiksa.
- Jalankan tes terarah selama implementasi dan satu rangkaian regresi penuh pada kandidat final sebelum menutup milestone. Jika perbaikan mengubah kandidat yang sudah diuji, verifikasi ulang. Untuk tugas dokumentasi non-milestone, gunakan pemeriksaan yang relevan; nyatakan tes yang tidak dijalankan dan alasannya.
- Ringkas hasil tes yang lulus; sertakan detail yang dibutuhkan untuk menindaklanjuti kegagalan. Hindari refactoring, dependensi, dan perubahan di luar cakupan yang tidak diperlukan.

## Privasi metadata Git
- Pemilik menerima risiko privasi email author dan committer non-noreply pada commit lama, termasuk jika riwayat kelak tersedia untuk publik. Metadata historis yang disetujui ini saja bukan alasan menahan commit atau push.
- Jangan rewrite history, rebase, amend commit lama, atau force push untuk mengganti metadata tersebut. Verifikasi author dan committer memakai GitHub noreply sebelum membuat commit baru.
- Tetap hentikan push dan laporkan tanpa menampilkan nilai sensitif jika ditemukan kredensial, secrets, data keuangan pribadi, atau risiko keamanan baru.

## Workflow dokumentasi dan Git otomatis
1. Setelah milestone selesai dan tes lulus, perbarui dokumentasi yang relevan (`README.md` atau `docs/`). Bedakan hasil yang terverifikasi, pekerjaan yang masih berlangsung, dan rencana.
2. Sebelum staging, periksa status Git, diff, file belum terlacak, dan aturan `.gitignore`. Tinjau nama file sebelum membaca diff yang aman. Jangan buka isi file yang diduga sensitif. Jangan commit database, laporan pribadi, data keuangan asli, token, atau kredensial. Jika ada temuan sensitif atau perubahan di luar cakupan, hentikan commit dan push; laporkan tanpa menampilkan isinya.
3. Stage hanya path relevan yang telah ditinjau (`git add -- <path>`), bukan `git add .` atau staging massal. Periksa daftar file staged, tinjau diff, dan jalankan `git diff --cached --check`. Buat commit otomatis dengan Conventional Commits jika semua pemeriksaan lulus.
4. Izin auto-push hanya berlaku untuk workspace `C:\AI-Project\personal-finance-hermes`, branch lokal `main`, dan remote `origin` dengan URL fetch dan push `https://github.com/HekalMaulana/personal-finance-ai-agent.git`. Jangan menerapkan izin ini pada repository lain. Cocokkan tujuan sebelum push dan pastikan remote `main` tidak berubah sejak pemeriksaan awal serta push hanya membawa commit yang telah diperiksa untuk milestone ini.
5. Setelah commit berhasil, lakukan push normal dengan `git push origin main:main`. Verifikasi commit pada remote dengan `git ls-remote --exit-code origin refs/heads/main` dan bandingkan hash dengan commit lokal. Laporkan bila push atau verifikasi jarak jauh gagal; jangan mengklaim sukses hanya dari status lokal.
6. Hentikan push dan laporkan jika tes gagal, ada file sensitif, remote berubah atau tidak dapat diverifikasi, atau ada konflik, divergensi, maupun penolakan Git. Jangan force push (termasuk `--force-with-lease`), menulis ulang riwayat, mengubah visibility, atau mengubah/menghapus remote.
7. Laporkan perubahan, hasil tes, hash commit, hasil push yang terverifikasi, dan status Git.
