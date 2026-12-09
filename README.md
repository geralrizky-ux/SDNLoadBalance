# Adaptive Load Balancing pada Software-Defined Networking (SDN)

Implementasi dan evaluasi **adaptive load balancing pada jaringan Software-Defined Networking (SDN)** menggunakan mekanisme **Make-before-break (MBB)**. Eksperimen menggunakan topologi diamond dengan dua jalur antara Host H1 dan H2, Open vSwitch (OVS), controller Ryu, dan OpenFlow 1.3.

> **Status penelitian:** batch eksperimen resmi V5.4.3 telah diselesaikan. Folder `DEMO/` berisi demonstrasi operasional terpisah yang dijalankan pada 8 Desember 2026. Data DEMO tidak digabungkan dengan dataset eksperimen resmi.

## Daftar Isi

- [Latar Belakang dan Tujuan](#latar-belakang-dan-tujuan)
- [Arsitektur dan Topologi](#arsitektur-dan-topologi)
- [Lingkungan dan Teknologi](#lingkungan-dan-teknologi)
- [Controller dan Mekanisme MBB](#controller-dan-mekanisme-mbb)
- [Rancangan Eksperimen Resmi](#rancangan-eksperimen-resmi)
- [Ringkasan Hasil Eksperimen Resmi](#ringkasan-hasil-eksperimen-resmi)
- [Demonstrasi Operasional 8 Desember 2026](#demonstrasi-operasional-8-desember-2026)
- [Struktur Direktori](#struktur-direktori)
- [Menjalankan Lingkungan](#menjalankan-lingkungan)
- [Validasi Script DEMO](#validasi-script-demo)
- [Integritas Data dan Reproduksibilitas](#integritas-data-dan-reproduksibilitas)
- [Keterbatasan dan Catatan Interpretasi](#keterbatasan-dan-catatan-interpretasi)

## Latar Belakang dan Tujuan

Jaringan dengan beberapa jalur dapat memanfaatkan jalur alternatif ketika jalur aktif mengalami peningkatan beban atau gangguan. Proyek ini mengimplementasikan pendekatan adaptive load balancing pada SDN dengan controller Ryu. Pemilihan jalur mempertimbangkan metrik jaringan, termasuk utilisasi dan delay, sedangkan perpindahan jalur dirancang menggunakan mekanisme Make-before-break.

Tujuan utama proyek:

1. Membangun lingkungan SDN dengan dua jalur alternatif antara H1 dan H2.
2. Mengimplementasikan adaptive load balancing melalui controller Ryu dan OpenFlow 1.3.
3. Mengevaluasi perilaku jaringan pada skenario Normal, Congestion, dan Disruption.
4. Membandingkan hasil mode Baseline dan Adaptive berdasarkan metrik performa jaringan.
5. Mendokumentasikan proses perpindahan jalur dan pemulihan konektivitas dengan log controller, flow table, serta hasil pengujian trafik.

## Arsitektur dan Topologi

Topologi yang digunakan adalah diamond topology dengan empat switch dan empat host.

```text
                       +---------+
                       |    S2   |  Path A: 50 Mbps
                       +---------+
                      /           \
                     /             \
+---------+    +---------+       +---------+    +---------+
|   H1    |----|    S1   |       |    S4   |----|   H2    |
|10.0.0.1 |    +---------+       +---------+    |10.0.0.2 |
+---------+         \               /
                     \             /
                      +---------+
                      |    S3   |  Path B: 100 Mbps
                      +---------+

Schematic: H1 -- S1 -- (S2 or S3) -- S4 -- H2
```

### Host

| Host | Alamat IP |
|---|---|
| H1 | `10.0.0.1` |
| H2 | `10.0.0.2` |
| H3 | `10.0.0.3` |
| H4 | `10.0.0.4` |

H1 dan H2 digunakan sebagai endpoint utama pengujian TCP. H3 digunakan sebagai sumber trafik tambahan pada skenario congestion. H4 merupakan host tambahan pada topologi.

### Jalur dan kapasitas

| Jalur | Rute | Kapasitas bottleneck |
|---|---|---:|
| Path A | H1–S1–S2–S4–H2 | 50 Mbps |
| Path B | H1–S1–S3–S4–H2 | 100 Mbps |

Pembatasan bandwidth bottleneck diterapkan menggunakan Linux Traffic Control (TBF). Konfigurasi yang tercatat pada lingkungan eksperimen adalah 50 Mbit pada S2 `eth2` dan 100 Mbit pada S3 `eth2`.

### Port yang relevan

| Switch | Interface | Koneksi |
|---|---|---|
| S1 | `eth1` / OF port 1 | S2 |
| S1 | `eth2` / OF port 2 | S3 |
| S1 | `eth3` / OF port 3 | H1 |
| S2 | `eth1` / OF port 1 | S1 |
| S2 | `eth2` / OF port 2 | S4; bottleneck Path A |
| S3 | `eth1` / OF port 1 | S1 |
| S3 | `eth2` / OF port 2 | S4; bottleneck Path B |
| S4 | `eth1` / OF port 1 | S2 |
| S4 | `eth2` / OF port 2 | S3 |
| S4 | `eth3` / OF port 3 | H2 |

### Management network

| Perangkat | Alamat management |
|---|---|
| Ubuntu / Ryu | `192.168.77.1` |
| S1 | `192.168.77.2` |
| S2 | `192.168.77.3` |
| S3 | `192.168.77.4` |
| S4 | `192.168.77.5` |

Controller menerima koneksi OpenFlow melalui TCP port `6633`.

### Switch DPID

| Switch | DPID yang tercatat |
|---|---|
| S1 | `0x5e8ad40ab841` |
| S2 | `0x6a78e4b45c44` |
| S3 | `0x0eea535180b45` |
| S4 | `0x03e0bc652a744` |

## Lingkungan dan Teknologi

| Komponen | Teknologi / versi yang digunakan |
|---|---|
| Emulator jaringan | GNS3 |
| Sistem operasi VM | Ubuntu Linux pada VirtualBox |
| Switching | Open vSwitch (OVS) dalam Docker container |
| SDN controller | Ryu 4.34 |
| Python | 3.10.16 |
| OpenFlow | OpenFlow 1.3 |
| Traffic generator | iPerf3 |
| Network diagnostic | `ping`, Wireshark |
| Bandwidth shaping | Linux `tc` dengan TBF |

Ryu dijalankan melalui virtual environment `~/ryu-env`. Switch menggunakan bridge `br0`, dengan controller yang dikonfigurasi pada `tcp:192.168.77.1:6633`.

## Controller dan Mekanisme MBB

File controller yang digunakan untuk batch eksperimen resmi V5.4.3 Adaptive adalah:

```text
adaptive_controller_gns3_v5_4_3_adaptive.py
```

SHA-256 file controller yang tercatat dan diverifikasi:

```text
2e6067ec66ae9543a9e95351572e47d35d9d98ef02cdc471eda1ecb910ac5523
```

Controller menggunakan metrik jaringan, termasuk utilisasi dan delay, dalam proses penilaian jalur. Mekanisme Make-before-break dirancang agar jalur baru dipasang sebelum jalur lama dibersihkan. Log yang digunakan untuk audit proses antara lain mencakup peristiwa migrasi jalur, pengiriman FlowMod, hasil audit FlowMod, dan konfirmasi barrier.

Secara konseptual, urutan MBB yang perlu dibuktikan adalah:

1. Controller menentukan jalur alternatif.
2. Flow pada jalur baru dipasang.
3. Controller memperoleh konfirmasi barrier bahwa operasi pemasangan telah diproses.
4. Flow pada jalur lama dibersihkan setelah jalur baru siap.

Keberadaan satu log migrasi atau perubahan output port saja tidak cukup untuk membuktikan seluruh urutan MBB. Bukti perlu dibaca bersama log controller dan flow table yang relevan.

## Rancangan Eksperimen Resmi

Dataset resmi menggunakan controller V5.4.3 dan dipisahkan berdasarkan skenario serta mode pengujian.

| Skenario | Baseline | Adaptive | Total |
|---|---:|---:|---:|
| Normal | 5 run | 5 run | 10 run |
| Congestion | 5 run | 5 run | 10 run |
| Disruption | 5 run | 5 run | 10 run |
| **Total** | **15 run** | **15 run** | **30 run** |

Ringkasan batch resmi berada di:

```text
results/V543_ADAPTIVE/MASTER_REKAP_V543_REV5_20261206.txt
```

Folder hasil utama:

```text
results/V543_ADAPTIVE/
├── Normal_Scenario_20261205/
├── Congestion_Scenario_20261205/
└── Disruption_Scenario_20261205/
```

Nama subfolder di dalam masing-masing skenario memisahkan mode `Baseline` dan `Adaptive`.

### Metrik evaluasi

Metrik yang digunakan dalam rangkaian pengujian mencakup:

- TCP throughput dan retransmission.
- UDP throughput, jitter, dan packet loss.
- Packet loss / konektivitas ICMP pada pengujian yang relevan.
- Utilisasi port dan informasi kapasitas link.
- Peristiwa migrasi jalur serta audit pemasangan flow pada controller.

## Ringkasan Hasil Eksperimen Resmi

Angka berikut merupakan ringkasan hasil batch resmi V5.4.3 yang telah direkap, bukan hasil DEMO 8 Desember.

### Normal

- Throughput TCP yang ditargetkan pada skenario normal: 20 Mbps.
- Rata-rata TCP retransmission Baseline: 193,2.
- Rata-rata TCP retransmission Adaptive: 12,4.
- Penurunan retransmission Adaptive terhadap Baseline: sekitar **93,58%**.

Hasil ini menunjukkan penurunan retransmission pada mode Adaptive dalam kondisi normal berdasarkan batch pengujian tersebut.

### Congestion

- Rata-rata TCP retransmission Baseline: 719,8.
- Rata-rata TCP retransmission Adaptive: 172.
- Penurunan retransmission: sekitar **76,10%**.
- Rata-rata UDP receiver throughput: Baseline 27,84 Mbps; Adaptive 35 Mbps.
- Rata-rata UDP packet loss: Baseline 20,03%; Adaptive 0,0271%.
- Rata-rata UDP jitter: Baseline 0,5572 ms; Adaptive 0,1502 ms.
- Peristiwa migrasi tercatat pada 3 dari 5 run Adaptive Congestion.

Hasil ini memperlihatkan perbedaan performa antara Baseline dan Adaptive pada metrik yang dicatat. Migrasi tidak boleh diklaim terjadi pada seluruh run Congestion karena catatan migrasi hanya teridentifikasi pada 3 dari 5 run Adaptive.

### Disruption

- Rata-rata TCP retransmission Baseline: 4726,8.
- Rata-rata TCP retransmission Adaptive: 37,2.
- Penurunan retransmission: sekitar **99,21%**.
- Rata-rata ping packet loss Baseline: 11,09%; Adaptive: 0%.
- Bukti failover/MBB pada log eksperimen Adaptive Disruption tercatat pada 5 dari 5 run.

Hasil ini menunjukkan bahwa mode Adaptive memiliki retransmission dan packet loss ICMP yang lebih rendah dalam batch Disruption yang diuji. Pengukuran `migration_elapsed_ns`, bila muncul pada log, merupakan pengukuran internal controller dan tidak boleh langsung dianggap sebagai waktu pemulihan end-to-end.

> Untuk angka per-run, variasi, dan bukti terperinci, gunakan file rekap serta log asli pada `results/V543_ADAPTIVE/`. Ringkasan di README ini tidak menggantikan data mentah.

## Demonstrasi Operasional 8 Desember 2026

Selain eksperimen resmi, dibuat direktori `DEMO/` untuk mendemonstrasikan skenario secara operasional. Hasil DEMO **terpisah dari dataset resmi V5.4.3**.

### Hasil DEMO

| Skenario | Hasil yang tercatat |
|---|---|
| Normal | TCP 60 detik; sender dan receiver 20 Mbps; sekitar 143 MB; 31 retransmission; iPerf3 exit code 0 |
| Congestion | TCP 20 Mbps selama 60 detik, 106 retransmission; UDP 35 Mbps selama 55 detik; receiver jitter 0,353 ms; receiver loss 140/166.185 datagram (0,084%); kedua proses exit code 0 |
| Link Failure | S2 `eth2` diperintahkan DOWN selama 20 detik lalu UP; TCP 20 Mbps selama 60 detik; 91 retransmission; iPerf3 exit code 0; perintah pemulihan link berhasil |
| Restore | `Restoration command: SUCCESS` |

### Script DEMO

| Script | Fungsi |
|---|---|
| `DEMO/scripts/00_monitor.sh` | Mengambil status flow dan link selama demonstrasi |
| `DEMO/scripts/01_normal.sh` | Menjalankan trafik TCP pada skenario normal |
| `DEMO/scripts/02_congestion.sh` | Menjalankan trafik TCP dan UDP secara bersamaan |
| `DEMO/scripts/03_link_failure.sh` | Menjalankan trafik TCP dan simulasi link failure pada S2 `eth2` |
| `DEMO/scripts/04_restore_topology.sh` | Mengaktifkan kembali link dan memeriksa pemulihan topologi |
| `DEMO/scripts/05_demo_summary.sh` | Membuat rekap hasil log DEMO |

Seluruh script tersebut telah lolos pemeriksaan sintaks `bash -n` pada saat divalidasi.

### Log DEMO

```text
DEMO/
├── scripts/
├── logs/
│   ├── NORMAL/
│   ├── CONGESTION/
│   ├── LINK_FAILURE/
│   └── RESTORE/
├── evidence/
│   ├── NORMAL/
│   ├── CONGESTION/
│   └── LINK_FAILURE/
└── DEMO_SUMMARY.txt
```

File rekap yang dihasilkan:

```text
DEMO/DEMO_SUMMARY.txt
```

Arsip log yang dibuat untuk pemeriksaan:

```text
DEMO_logs_review.zip
```

### Catatan interpretasi DEMO

Log monitor DEMO menampilkan `MULTIPLE PATHS - CHECK FLOWS` dan `S2 eth2: UP` pada seluruh sampel yang tersimpan, termasuk log monitor untuk Link Failure. Status `MULTIPLE PATHS` berasal dari pemeriksaan agregat yang belum memisahkan setiap koneksi berdasarkan 4-tuple/source port. Karena itu, status tersebut tidak dapat digunakan sebagai bukti bahwa satu koneksi TCP menggunakan beberapa jalur.

Demikian pula, log skenario mencatat perintah untuk menurunkan dan menaikkan link, tetapi sampel monitor yang tersimpan tidak memperlihatkan kondisi DOWN. Maka, hasil DEMO dapat digunakan untuk menunjukkan bahwa perintah skenario dan proses iPerf3 selesai, tetapi **belum cukup untuk membuktikan perpindahan jalur otomatis atau seluruh urutan MBB**.

## Struktur Direktori

Struktur berikut merangkum lokasi utama yang digunakan selama pengerjaan. Beberapa file historis dan bukti tambahan dapat berada di subdirektori lain.

```text
sdn-project/
├── adaptive_controller_gns3_v5_4_3_adaptive.py
├── results/
│   └── V543_ADAPTIVE/
│       ├── MASTER_REKAP_V543_REV5_20261206.txt
│       ├── Normal_Scenario_20261205/
│       ├── Congestion_Scenario_20261205/
│       └── Disruption_Scenario_20261205/
└── DEMO/
    ├── scripts/
    ├── logs/
    ├── evidence/
    └── DEMO_SUMMARY.txt
```

## Menjalankan Lingkungan

Langkah berikut merupakan referensi untuk menjalankan controller final pada lingkungan yang sudah dikonfigurasi. GNS3 project, Docker container OVS, alamat management, bridge, dan konektivitas jaringan perlu tersedia terlebih dahulu.

Aktifkan virtual environment Ryu:

```bash
source ~/ryu-env/bin/activate
```

Dari direktori yang berisi file controller final, jalankan:

```bash
ryu-manager adaptive_controller_gns3_v5_4_3_adaptive.py
```

Controller menggunakan OpenFlow 1.3 dan mendengarkan koneksi switch pada TCP port `6633`. Jangan menjalankan controller kedua pada port yang sama.

### Menjalankan script DEMO

Script DEMO dijalankan dari direktori proyek `DEMO` setelah topologi dan layanan yang dibutuhkan tersedia. Contoh pemanggilan:

```bash
cd ~/sdn-project/DEMO
bash scripts/01_normal.sh
bash scripts/02_congestion.sh
bash scripts/03_link_failure.sh
bash scripts/04_restore_topology.sh
bash scripts/05_demo_summary.sh
```

`00_monitor.sh` merupakan monitor terpisah dan perlu dijalankan sesuai prosedur demonstrasi. Perhatikan catatan keterbatasan monitor sebelum menggunakan output-nya sebagai bukti jalur.

> Perintah di atas adalah petunjuk operasional DEMO, bukan instruksi untuk mengulang eksperimen resmi. Eksperimen resmi telah selesai dan tidak perlu dijalankan ulang untuk menggunakan repository ini.

## Validasi Script DEMO

Untuk memeriksa sintaks seluruh script tanpa menjalankan skenario jaringan:

```bash
cd ~/sdn-project/DEMO
for script in scripts/*.sh; do
    bash -n "$script" && echo "[VALID] $script"
done
```

Untuk membaca rekap DEMO:

```bash
cat ~/sdn-project/DEMO/DEMO_SUMMARY.txt
```

## Integritas Data dan Reproduksibilitas

Hal-hal berikut merupakan aturan penting untuk menjaga validitas penelitian:

1. **Jangan mengubah file controller final V5.4.3 Adaptive** yang digunakan pada batch resmi. Hash SHA-256 dicantumkan pada bagian [Controller dan Mekanisme MBB](#controller-dan-mekanisme-mbb) sebagai identitas file yang tercatat.
2. **Jangan mengulang 30 run eksperimen resmi** hanya untuk membuat DEMO atau memperbarui README.
3. **Jangan mencampurkan dataset** dari versi historis V5, V5.1, V5.2, V5.4.1, atau batch lain dengan hasil resmi V5.4.3.
4. **Pisahkan DEMO dari hasil penelitian resmi.** Simpan log DEMO hanya di `DEMO/logs/` dan hasil penelitian resmi di `results/V543_ADAPTIVE/`.
5. Jangan menghapus atau menimpa log, screenshot, flow snapshot, maupun bukti eksperimen yang sudah tersimpan.
6. Setiap angka dalam laporan ilmiah harus dapat ditelusuri kembali ke log atau file rekap yang sesuai.
7. Bedakan keberhasilan menjalankan perintah, keberhasilan konektivitas, perpindahan jalur, dan pembuktian seluruh tahapan MBB. Keempat hal tersebut bukan klaim yang sama.

## Keterbatasan dan Catatan Interpretasi

- README ini merangkum konfigurasi dan hasil yang tercatat selama diskusi serta rekap eksperimen. README tidak menggantikan pemeriksaan ulang file log mentah.
- Monitor DEMO saat ini mengagregasikan flow sehingga label `MULTIPLE PATHS` belum valid untuk menyimpulkan satu koneksi berpindah atau menggunakan lebih dari satu jalur.
- Sampel monitor Link Failure yang tersedia selalu menunjukkan S2 `eth2: UP`, sehingga log monitor tersebut belum menjadi bukti independen bahwa link teramati DOWN selama 20 detik.
- Hasil iPerf3 dengan exit code 0 menunjukkan proses pengujian selesai, tetapi tidak dengan sendirinya membuktikan failover atau MBB.
- Kesimpulan efektivitas metode harus merujuk pada dataset eksperimen resmi V5.4.3 dan bukti controller/flow yang relevan, bukan pada angka DEMO.

## Lisensi

Lisensi repository belum ditentukan. Tambahkan file `LICENSE` sebelum menyatakan repository ini sebagai open-source dengan lisensi tertentu.
