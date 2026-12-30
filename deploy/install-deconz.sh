#!/bin/sh
# Installs deCONZ for the RaspBee II. Run once with sudo, then reboot.
set -e

# Free the serial port for the RaspBee: no login console, hardware on.
raspi-config nonint do_serial_cons 1
raspi-config nonint do_serial_hw 0

wget -qO- https://phoscon.de/apt/deconz.pub.key | gpg --dearmor --yes -o /usr/share/keyrings/deconz.gpg
echo 'deb [arch=arm64 signed-by=/usr/share/keyrings/deconz.gpg] https://phoscon.de/apt/deconz generic main' \
    > /etc/apt/sources.list.d/deconz.list
apt-get update
apt-get install -y deconz-qt6
systemctl enable deconz

echo
echo "Done. Now restart the Pi:  sudo reboot"
