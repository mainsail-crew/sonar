#!/usr/bin/env python3
"""
Sonar - A WiFi Keepalive Daemon in Python

This program pings a target (e.g., the router) at regular intervals to detect a
WiFi outage. If an outage is detected, it attempts to restore the WiFi
connection by using various methods, such as wpa_cli reassociation, restarting
the dhcpcd service, or restarting the NetworkManager service.

Configuration:
  The program loads optional parameters from a configuration file (default:
  sonar.conf) in INI format. For example:

    [sonar]
    enable: true
    debug_log: false
    persistent_log: false
    target: auto
    count: 3
    interval: 60
    restart_threshold: 10

  If "auto" is set for the target, the default gateway (router IP) is determined
  automatically.

Note: If persistent_log is enabled, logs will be written to /var/log/sonar.log.
"""

import subprocess
import time
import configparser
import os
import re
import sys
import shutil
import logging


# Checks in a row without a default route before Sonar restarts a lost WiFi link.
# Leaves enough time for a normal boot (see #12).
NO_ROUTE_RESTART_CHECKS = 3


class SonarDaemon:
    """Sonar - A WiFi Keepalive Daemon"""

    def __init__(self, config_path=None):
        self.config = {}
        # Last WiFi interface that carried the default route, and how many
        # consecutive checks have found no default route at all.
        self.last_wifi_interface = None
        self.no_route_checks = 0
        # Set by get_default_gateway(): True only when `ip route` succeeded and
        # returned no default route at all, as opposed to a failed lookup or a
        # default route Sonar cannot parse (for example `default dev ppp0`).
        self.default_route_missing = False
        # Set up logging
        self.logger = logging.getLogger("sonar")
        self.logger.setLevel(logging.INFO)
        formatter = logging.Formatter('[%(asctime)s] %(message)s',
                                      datefmt='%m/%d/%Y %H:%M:%S')

        # Clear existing handlers
        self.logger.handlers = []

        # Set up console logging
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(formatter)
        self.logger.addHandler(ch)

        # Load configuration
        self.load_config(config_path)

        # Set up persistant logging if enabled
        if self.config['persistent_log']:
            log_file = "/var/log/sonar.log"
            try:
                formatter = logging.Formatter('[%(asctime)s] %(message)s',
                                              datefmt='%m/%d/%Y %H:%M:%S')
                fh = logging.FileHandler(log_file)
                fh.setFormatter(formatter)
                self.logger.addHandler(fh)
            except PermissionError:
                self.logger.warning(f"No permission to write to {log_file}. "
                                    f"Using stdout instead.")

        self.logger.info("Starting Sonar – WiFi Keepalive Daemon.")

        self.logger.info(f"Configuration loaded:")
        self.logger.info(f"  enable: {self.config['enable']}")
        self.logger.info(f"  debug_log: {self.config['debug_log']}")
        self.logger.info(f"  persistent_log: {self.config['persistent_log']}")
        self.logger.info(f"  target: {self.config['target']}")
        self.logger.info(f"  count: {self.config['count']}")
        self.logger.info(f"  interval: {self.config['interval']}")
        self.logger.info(f"  restart_threshold: {self.config['restart_threshold']}")

        # Set debug level if needed
        if self.config['debug_log']:
            self.logger.setLevel(logging.DEBUG)
            self.logger.debug("Debug logging enabled.")

    def load_config(self, config_path=None):
        cp = configparser.ConfigParser(inline_comment_prefixes='#')

        if config_path and os.path.exists(config_path):
            try :
                cp.read(config_path)
            except Exception as e:
                self.logger.warning(f"Error reading configuration file: {e}")
        else:
            self.logger.warning("No configuration file found. Using default values.")

        cp['DEFAULT'] = {
            'enable': 'false',
            'debug_log': 'false',
            'persistent_log': 'false',
            'target': 'auto',
            'count': '3',
            'interval': '60',
            'restart_threshold': '10'
        }

        if not cp.has_section('sonar'):
            cp.add_section('sonar')

        self.config = {
            'enable': cp.getboolean('sonar', 'enable'),
            'debug_log': cp.getboolean('sonar', 'debug_log'),
            'persistent_log': cp.getboolean('sonar', 'persistent_log'),
            'target': cp.get('sonar', 'target'),
            'count': cp.getint('sonar', 'count'),
            'interval': cp.getint('sonar', 'interval'),
            'restart_threshold': cp.getint('sonar', 'restart_threshold')
        }

    def _is_service_active(self, service_name):
        try:
            result = subprocess.run(["systemctl", "is-active", service_name],
                                    capture_output=True, text=True)
            return result.stdout.strip() == "active"
        except Exception:
            return False

    def get_default_gateway(self):
        # Regex pattern to extract gateway, device name, source IP, and metric
        pattern = r'default via (\S+)\s+dev (\S+)(?:.*?\bsrc (\S+))?(?:.*?\bmetric (\d+))?'
        self.default_route_missing = False

        try:
            route_output = subprocess.run(["ip", "route", "show", "default"],
                                          capture_output=True, text=True)

            if route_output.returncode != 0:
                self.logger.warning(f"Error retrieving default route: {route_output.stderr}")
                return None

            if route_output.stdout == "":
                self.logger.warning("No default route found.")
                self.default_route_missing = True
                return None

            matches = re.findall(pattern, route_output.stdout)

            if not matches:
                self.logger.warning("No matching routes found.")
                # A default route exists, so the series of misses is over
                self.no_route_checks = 0
                return None

            # Sort matches by metric (ascending; missing metric -> 0)
            matches.sort(key=lambda x: int(x[3]) if x[3] else 0)

            return {
                'gateway': matches[0][0],  # Gateway IP
                'interface': matches[0][1],  # Device name (e.g., wlan0)
                'src': matches[0][2] or None,  # Source IP (absent on static routes)
                'metric': int(matches[0][3]) if matches[0][3] else 0  # Metric (may be absent)
            }
        except Exception as e:
            self.logger.error(f"Error retrieving default gateway: {e}")
            return None

    def get_wifi_interfaces(self):
        """Return the names of all wireless network interfaces."""
        try:
            return sorted(name for name in os.listdir("/sys/class/net")
                          if os.path.isdir(f"/sys/class/net/{name}/wireless"))
        except OSError:
            return []

    def _get_command_output(self, command):
        """Return the output of a command, or None if it failed."""
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=10, env={**os.environ, "LC_ALL": "C"})
        except (OSError, subprocess.SubprocessError) as e:
            self.logger.debug(f"Error executing {command[0]}: {e}")
            return None
        return result.stdout if result.returncode == 0 else None

    def _has_ipv4_address(self, interface):
        """Check for a usable IPv4 address. Returns None if the lookup failed."""
        output = self._get_command_output(["ip", "-4", "-o", "addr", "show",
                                           "dev", interface])
        if output is None:
            return None
        # dhcpcd assigns 169.254.x.x when it gets no answer from a DHCP server
        return any(not address.startswith("169.254.")
                   for address in re.findall(r'\binet (\S+)', output))

    def _get_permanent_mac(self, interface):
        """Return the permanent MAC address, or None if the lookup failed."""
        output = self._get_command_output(["ip", "-o", "link", "show",
                                           "dev", interface])
        # "permaddr" is only shown if the current address differs from it, for
        # example because NetworkManager randomizes it while scanning
        match = (re.search(r'\bpermaddr (\S+)', output or "")
                 or re.search(r'\blink/ether (\S+)', output or ""))
        return match.group(1).lower() if match else None

    def _has_wifi_client_config(self, interface):
        """Check if a restart could connect this interface to a WiFi network.

        Returns None if this cannot be determined.
        """
        if shutil.which("wpa_cli") and self._is_service_active("dhcpcd"):
            output = self._get_command_output(["wpa_cli", "-i", interface,
                                               "list_networks"])
            if output is None:
                return None
            # The first line is the table header
            for line in output.splitlines()[1:]:
                network_id = line.split("\t")[0]
                mode = self._get_command_output(["wpa_cli", "-i", interface,
                                                 "get_network", network_id,
                                                 "mode"])
                # wpa_cli prints "FAIL" if it cannot read the value
                if mode is None or not mode.strip().isdigit():
                    return None
                # 0 = client, other modes are for example access points (2)
                if mode.strip() == "0":
                    return True
            return False

        if not self._is_service_active("NetworkManager"):
            return None

        output = self._get_command_output(["nmcli", "-t", "-f",
                                           "UUID,TYPE,AUTOCONNECT",
                                           "connection", "show"])
        if output is None:
            return None

        for line in output.splitlines():
            uuid, _, settings = line.partition(":")
            # Without autoconnect, a restart does not bring the profile back
            if settings != "802-11-wireless:yes":
                continue
            details = self._get_command_output(
                ["nmcli", "-t", "-f",
                 "connection.interface-name,802-11-wireless.mode,"
                 "802-11-wireless.mac-address",
                 "connection", "show", uuid])
            if details is None:
                return None
            values = dict(detail.split(":", 1)
                          for detail in details.splitlines() if ":" in detail)
            bound_to = values.get("connection.interface-name", "")
            mode = values.get("802-11-wireless.mode", "")
            if (bound_to not in ("", interface)
                    or mode not in ("", "infrastructure")):
                continue

            # The profile can be restricted to one adapter. nmcli may escape ":"
            bound_mac = values.get("802-11-wireless.mac-address", "")
            bound_mac = bound_mac.replace("\\", "").lower()
            if not bound_mac:
                return True
            device_mac = self._get_permanent_mac(interface)
            if device_mac is None:
                return None
            if bound_mac == device_mac:
                return True
        return False

    def _is_wifi_lost(self, interface):
        """Check if this interface should be connected to a WiFi, but is not.

        A missing default route alone does not prove this: hotspots and
        networks without a gateway have none either, and WiFi may be unused.
        """
        if self._has_ipv4_address(interface) is not False:
            return False

        is_configured = self._has_wifi_client_config(interface)
        if is_configured is None:
            # Unknown, so rely on whether this interface worked before
            return interface == self.last_wifi_interface
        return is_configured

    def handle_missing_route(self):
        """Restart a lost WiFi link when the default route stays missing.

        The regular ping check never runs without a default route.
        """
        self.no_route_checks += 1
        if self.no_route_checks < NO_ROUTE_RESTART_CHECKS:
            return
        self.no_route_checks = 0

        lost_interfaces = [interface for interface in self.get_wifi_interfaces()
                           if self._is_wifi_lost(interface)]
        if not lost_interfaces:
            self.logger.debug("No lost WiFi connection found. Not restarting.")
            return

        if self.last_wifi_interface in lost_interfaces:
            interface = self.last_wifi_interface
        else:
            interface = lost_interfaces[0]
        self.logger.info(f"No default route for {NO_ROUTE_RESTART_CHECKS} checks"
                         f" in a row – treating WiFi on {interface} as lost.")
        self.restart_wifi(interface)

    def restart_wifi(self, interface="wlan0"):
        exists_wpa_cli = shutil.which("wpa_cli")
        is_dhcpcd_active = self._is_service_active("dhcpcd")
        is_network_manager_active = self._is_service_active("NetworkManager")

        self.logger.info("Attempting to restart WiFi connection...")
        if exists_wpa_cli and is_dhcpcd_active:
            try:
                subprocess.run(["wpa_cli", "-i", interface, "reassociate"],
                               check=True)
                self.logger.info("WiFi reconnected using wpa_cli reassociate.")
                subprocess.run(["systemctl", "restart", "dhcpcd.service"],
                               check=True)
                self.logger.info("dhcpcd service restarted.")
            except subprocess.CalledProcessError:
                self.logger.warning("wpa_cli reassociate failed or failed to"
                                    " restart dhcpcd.")
        elif is_network_manager_active:
            try:
                subprocess.run(["systemctl", "restart",
                                "NetworkManager.service"], check=True)
                self.logger.info("NetworkManager service restarted.")
            except subprocess.CalledProcessError:
                self.logger.warning("Restarting NetworkManager failed.")
        else:
            self.logger.error("No active service found to restart WiFi"
                              " connection.")

    def ping_target(self, target, count):
        try:
            result = subprocess.run(["ping", "-c", str(count), target],
                                    capture_output=True, text=True)
            if result.returncode != 0:
                return False

            if self.config['debug_log']:
                lines = result.stdout.splitlines()
                summary = lines[-1]
                self.logger.debug(f"Ping to {target} successful: {summary}")

            return True
        except Exception as e:
            self.logger.error(f"Error executing ping: {e}")
            return False

    def run(self):
        if not self.config['enable']:
            self.logger.info("Sonar is disabled in the configuration. Exiting.")
            sys.exit(0)

        while True:
            gateway = self.get_default_gateway()

            if not gateway:
                self.logger.warning("No default gateway found. Retrying...")
                if self.default_route_missing:
                    self.handle_missing_route()
                time.sleep(self.config['interval'])
                continue

            self.no_route_checks = 0

            if not gateway['interface'].startswith(('wl', 'wlan', 'wlp')):
                self.logger.debug(f"No WiFi interface active for the default gateway."
                                  f" {gateway['interface']} is not a WiFi interface."
                                  f" Retrying...")
                time.sleep(self.config['interval'])
                continue

            self.last_wifi_interface = gateway['interface']

            target = self.config['target']
            if target == "auto":
                target = gateway['gateway']

            if not self.ping_target(target, self.config['count']):
                restart_threshold = self.config['restart_threshold']
                self.logger.info(f"Connection lost – {target} is unreachable!")
                self.logger.info(f"Waiting {restart_threshold} seconds before"
                                 f" attempting a restart.")
                time.sleep(restart_threshold)

                retry_count = 0
                used_retries = 0
                # Repeat until a single ping is successful
                while not self.ping_target(target, 1):
                    retry_count += 1
                    used_retries += 1
                    self.restart_wifi(gateway['interface'])
                    self.logger.info("Waiting 10 seconds to re-establish the connection...")
                    time.sleep(10)
                    if retry_count == 3:
                        self.logger.warning(
                            f"Reconnection attempt failed after {retry_count} tries."
                            f" Pausing for {self.config['interval']} seconds.")
                        time.sleep(self.config['interval'])
                        retry_count = 0

                self.logger.info(f"Reconnected after {used_retries} attempts.")

            time.sleep(self.config['interval'])


if __name__ == "__main__":
    try:
        start_arg_config = None
        if len(sys.argv) > 1:
            start_arg_config = sys.argv[1]
        daemon = SonarDaemon(start_arg_config)
        daemon.run()
    except KeyboardInterrupt:
        print("\nSonar daemon interrupted by user. Exiting.")
        sys.exit(0)
