NMS-SM-RK3568 — образы для прошивки
===================================

Что внутри
----------
rk3568-br-emmc.dd   полный образ для eMMC (3152 MiB):
                    p1 BOOT (FAT32), p2 rootfs_a, p3 rootfs_b, p4 store
rk3568-br-sd.dd     тот же образ для SD-карты (метка store_sd)
boot.img            раздел p1 отдельно: boot.scr + ab.state
slot-a.img          корневая ФС слота A
slot-b.img          корневая ФС слота B
mbr.dat             таблица разделов
u-boot-rockchip.bin загрузчик (в образах он уже записан в сектор 64)
rk3568_ddr_1332MHz_v1.23.bin, rk356x_usbplug_v1.17.bin
                    загрузчики Rockchip для режима Maskrom
layout.env, mkdisk.py, boot.cmd.in
                    служебные файлы, без них burn.sh не работает
SHA256SUMS          контрольные суммы образов
README.txt          этот файл
burn.sh             прошивка eMMC (Maskrom, xrock) и SD-карты

Требования
----------
Linux, root, python3, dd (util-linux), xrock (только для прошивки eMMC).

Проверка целостности
--------------------
sha256sum -c SHA256SUMS

Прошивка SD-карты
-----------------
sudo ./burn.sh sd /dev/sdX

Устройство смотреть в lsblk: это должен быть носитель целиком, не раздел.
Занятый раздел скрипт считает ошибкой — размонтируйте его заранее.

Прошивка eMMC (плата в Maskrom, подключена по USB)
--------------------------------------------------
sudo ./burn.sh emmc              полная прошивка
sudo ./burn.sh emmc update       обновить p1 и оба слота, /opt не трогать
sudo ./burn.sh emmc update b     обновить только слот B
sudo ./burn.sh emmc boot a       переключить загрузку на слот A

Проверка после загрузки
-----------------------
cat /proc/cmdline                root=PARTUUID=...-02 (слот A) или -03 (слот B)
findmnt / /boot/firmware /opt
cat /boot/firmware/ab.state      ожидается slot=a tries=0 pending=0

Проверка A/B
------------
Переход на слот B (как при обновлении):

    echo "slot=b tries=0 pending=1" | sudo tee /boot/firmware/ab.state
    sync && reboot

Плата должна подняться со слота B: root=PARTUUID=...-03. Если слот B рабочий,
подтвердите загрузку:

    echo "slot=b tries=0 pending=0" | sudo tee /boot/firmware/ab.state

Если слот B не грузится, после трёх попыток загрузчик сам вернётся на слот A.

Проверка отката: записать "slot=b tries=2 pending=1" — следующая загрузка
достигнет лимита и переключится на слот A.

Загрузчик
---------
U-Boot 2024.01 уже внутри образов (сектор 64), отдельно прошивать не нужно.
Порядок опроса: mmc1 (SD), mmc0 (eMMC), затем nvme/scsi/usb/сеть.
