# buildroot-external-inmys

Buildroot customizations for Inmys devices.

Ветка `nms-sm-rk3568-6.12` — NMS-SM-RK3568, Linux 6.12, схема с двумя системными
слотами (A/B) и отдельным разделом данных.

Инструкция проверена в Ubuntu 22.04.

## Подготовка

```sh
wget https://buildroot.org/downloads/buildroot-2025.02.9.tar.gz
git clone -b nms-sm-rk3568-6.12-updated-firmware-format https://github.com/inmys/buildroot-external-inmys
tar -xf buildroot-2025.02.9.tar.gz
make BR2_EXTERNAL=$PWD/buildroot-external-inmys -C buildroot-2025.02.9 O=$PWD/output br_defconfig
```

## Сборка

```sh
make -C output
```

Результаты:

```text
output/images/Image
output/images/rk3568-inmys-smarc-evm.dtb
output/images/rootfs.ext2          # ext4, 1 ГиБ; при сборке образа растягивается до слота
output/images/u-boot-rockchip.bin  # U-Boot 2024.01, собирается здесь (см. ниже)
```

## U-Boot

U-Boot **собирается в этой же сборке** (`BR2_TARGET_UBOOT`, версия 2024.01 — та же,
что у прежнего эталонного бинарника), поэтому его состав и окружение под нашим
контролем:

| Что | Где | Зачем |
| :--- | :--- | :--- |
| `configs/uboot.defconfig` | конфиг U-Boot | база `rk3568` + наши опции |
| `dts/rockchip/rk3568-inmys-smarc-evm*.dts*` | `BR2_TARGET_UBOOT_CUSTOM_DTS_PATH` | DTS платы для U-Boot |
| `BR2_TARGET_UBOOT_FORMAT_CUSTOM_NAME="u-boot-rockchip.bin"` | defconfig | готовый артефакт как у эталона |

Что добавлено к базовому конфигу:

* `CONFIG_BOOTSTD`, `CONFIG_BOOTSTD_DEFAULTS`, `CONFIG_BOOTMETH_SCRIPT` — `bootflow scan`
  находит `/boot.scr` на FAT32-разделе;
* `CONFIG_USE_BOOTCOMMAND` + `CONFIG_BOOTCOMMAND` — то самое окружение эталона,
  включая подъём NPU по I2C перед загрузкой:

  ```text
  i2c dev 0; i2c mw 0x20 0xc4.1 0x26; i2c mw 0x20 0xb1.1 0x8f; mmc dev 1; mmc rescan; bootflow scan -b mmc1; mmc dev 0; mmc rescan; bootflow scan -b mmc0
  ```

* `CONFIG_CMD_FAT`, `CONFIG_FS_FAT`, `CONFIG_CMD_EXT4`, `CONFIG_FS_EXT4`,
  `CONFIG_CMD_FS_GENERIC` — `fatload`/`fatwrite`/`load` для `boot.scr`;
* `CONFIG_CMD_SETEXPR` — был выключен в эталоне, теперь доступен;
* `CONFIG_ENV_OFFSET=0xE00000` — окружение вынесено в «зазор» 16 МиБ перед p1.
  У rockchip по умолчанию `0x3f8000`, что попадает **внутрь образа U-Boot**:
  `saveenv` испортил бы загрузчик. Отсюда же «bad CRC» в логе эталона.

Логика A/B по-прежнему живёт **не в U-Boot**, а в `boot.scr` на p1: счётчик попыток
и выбранный слот хранятся в `/ab.state` (`fatload`/`fatwrite`). Так состояние
одинаково работает и на eMMC, и на SD и не теряется при обновлении загрузчика.

Загрузчик попадает в `burn/` целью `make uboot` (копия из `output/images`).

## Разметка

Единый источник истины — [`burn/layout.env`](./burn/layout.env). Ключ `SLOTS`
задаёт число системных разделов: `2` — A/B (Buildroot), `1` — один rootfs
(Ubuntu, свой `layout.env` в её репозитории). Инструмент `mkdisk.py` общий.

| Раздел | Смещение | Размер | Содержимое |
| :--- | :--- | :--- | :--- |
| MBR | 0 | 512 B | disk id `0x35680001` (eMMC) / `0x35680002` (SD) |
| U-Boot | сектор 64 | — | `u-boot-rockchip.bin` (сборка Buildroot) |
| p1 | сектор 32768 | 64 MiB | FAT32 `BOOT`: `/boot.scr`, `/ab.state` |
| p2 | +64 MiB | 1 GiB | rootfs A, ext4, `rootfs_a` |
| p3 | +1 GiB | 1 GiB | rootfs B, ext4, `rootfs_b` |
| p4 | +1 GiB | 1 GiB | данные, ext4, `store` / `store_sd` → `/opt` |

Итого 3152 MiB ≈ 3.1 GiB — достаточно носителя 4 ГБ, комфортно от 8 ГБ.

Размеры заданы в `layout.env` (`SLOT_MIB`, `STORE_MIB`). Слот равен размеру
`rootfs.ext2`: файловая система не растягивается, поэтому образ остаётся
маленьким. Нужно больше места — увеличьте `BR2_TARGET_ROOTFS_EXT2_SIZE`
в `configs/br_defconfig` и `SLOT_MIB` в `layout.env` согласованно; для `/opt` —
`STORE_MIB`.

PARTUUID: p1 `…-01`, слот A `…-02`, слот B `…-03`, данные `…-04`.

## Сборка образов

```sh
cd buildroot-external-inmys/burn
make            # rk3568-br-emmc.dd и rk3568-br-sd.dd
make boot       # только p1 (FAT32 с boot.scr и ab.state)
make check      # показать разметку готовых образов
make slots-only # образ без раздела данных (для обновления)
make release    # rk3568-br-release.tar.xz + SHA256SUMS для передачи заказчику
```

`make` собирает образы общим инструментом [`mkdisk.py`](./burn/mkdisk.py):
MBR, загрузчик, FAT32-раздел с `boot.scr`, копия rootfs в оба слота
(с подстановкой `PARTUUID` в `fstab`), пустой раздел данных.

Rootfs собирается размером 1 ГиБ (`BR2_TARGET_ROOTFS_EXT2_SIZE`) и попадает
в слот как есть — `mkdisk.py` только проверяет, что он влезает, и не меняет
размер файловой системы. Поэтому `.dd` остаётся маленьким (3.1 GiB, при
разреженной записи на хосте — единицы мегабайт). Если в систему добавляются
пакеты, увеличьте `BR2_TARGET_ROOTFS_EXT2_SIZE` **и** `SLOT_MIB`; при
несоответствии сборка остановится с подсказкой.

Результат в `burn/`:

```text
rk3568-br-emmc.dd        полный образ для eMMC
rk3568-br-sd.dd          полный образ для SD-карты
rk3568-br-emmc-slots.dd  без p4 (для обновления)
boot.img, slot-a.img, slot-b.img, mbr.dat, u-boot-rockchip.bin
```

## Прошивка

```sh
cd buildroot-external-inmys/burn
sudo ./burn.sh emmc                 # полная прошивка eMMC через Maskrom
sudo ./burn.sh emmc update          # MBR + U-Boot + p1 + слот A, p3/p4 сохраняются
sudo ./burn.sh emmc update b        # то же в слот B, boot.scr ставит pending=1
sudo ./burn.sh emmc boot a          # только p1: boot.scr и ab.state, слоты не трогаются
sudo ./burn.sh sd /dev/sdX          # запись на SD-карту
./burn.sh verify                    # проверка образов без прошивки
```

После прошивки eMMC: выключить питание, снять перемычку `X2`, включить питание.

Файлы проверяются на хосте до записи (`mkdisk.py check`, `check-boot`, сигнатуры
MBR и `RKNS`). Чтение обратно из flash — best-effort: загрузчик Maskrom не всегда
поддерживает чтение, а `xrock` при ошибке чтения всё равно возвращает 0, поэтому
недоступное чтение даёт предупреждение `[!] read-back not available`, а не ошибку.

## Как работает A/B

`/boot.scr` на p1 при каждой загрузке:

1. читает `/ab.state` (`slot`, `tries`, `pending`);
2. если `pending=1` — увеличивает `tries`; на третьей попытке переключает слот
   и сбрасывает `pending`;
3. сохраняет состояние обратно в `/ab.state`;
4. грузит `/boot/Image` и `/boot/<dtb>` из раздела выбранного слота
   и передаёт управление ядру с `root=PARTUUID=<слот>`.

`boot.scr` — legacy uImage ровно в том виде, как его делает `mkimage -T script`:
после 64-байтного заголовка идёт таблица длин `[длина скрипта][0]`, и только
потом текст. U-Boot ищет конец таблицы по нулевому слову; если положить текст
сразу за заголовком, загрузка падает с `Boot failed (err=1)` без пояснений.

Файл состояния (`/boot/firmware/ab.state` из Linux):

```text
slot=a        # активный слот: a или b
tries=0       # сколько раз пытались загрузить неподтверждённое обновление
pending=0     # 1 — идёт проверка нового слота, 0 — обновления нет
```

| Задача | Действие |
| :--- | :--- |
| Переключиться на другой слот | записать `slot=b`, `pending=0` |
| Установить обновление в слот B | прошить слот B, записать `slot=b`, `pending=1`, `tries=0` |
| Подтвердить успешную загрузку | записать `slot=<текущий>`, `pending=0`, `tries=0` |

Приоритет носителей задан `boot_targets` эталонного U-Boot: `mmc1 mmc0 …`,
то есть **SD-карта загружается раньше eMMC**. Если SD вставлена и содержит
систему — грузится она.

## Ограничения

* Загрузчик записан в одном экземпляре: прерывание его записи восстанавливается
  только через Maskrom.
* Автоматический откат работает, только если плата успевает перезагрузиться:
  нужен watchdog (`dw_wdt`), запущенный в ядре или в U-Boot. Без него после
  трёх неудачных попыток плата требует ручного цикла питания — счётчик при этом
  уже увеличен, и откат произойдёт на следующей загрузке.
* A/B не защищает от физического отказа накопителя.
* Откат системы не откатывает данные в `/opt` — версия схемы данных должна
  допускать работу предыдущей версии ПО.
