{
  networking.firewall = {
    enable = true;
    allowedTCPPorts = [ 22 ];
    allowPing = false;
  };
}
