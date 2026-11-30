"""Names of the device / module types and trouble types (0823 Trouble Detail).

Tables from the Interactive Protocol v2.00 R2.03 (Appendix D, E) and the ITv2 Usage
Guide for Absoluta Rev 1.05 (Appendix E: types 0x31..0x33, 0x41..0x43, 0x8F..0x93).
Codes that are not in the tables are shown as hexadecimal numbers, never guessed.
"""

from __future__ import annotations

# code: (English, Italian)
DEVICE_TYPES: dict[int, tuple[str, str]] = {
    0x00: ("System", "Sistema"),
    0x01: ("Zone device", "Dispositivo di zona"),
    0x02: ("Keypad device", "Tastiera"),
    0x03: ("Siren device", "Sirena"),
    0x04: ("Key fob", "Telecomando"),
    0x05: ("Proximity tag", "Chiave di prossimità"),
    0x06: ("Repeater", "Ripetitore"),
    0x10: ("AML module", "Modulo AML"),
    0x11: ("I/O expander", "Espansione I/O"),
    0x12: ("Zone expander", "Espansione zone"),
    0x13: ("Wireless transceiver", "Ricetrasmettitore wireless"),
    0x14: ("Power supply", "Alimentatore"),
    0x15: ("High current output module", "Modulo uscite ad alta corrente"),
    0x16: ("Output expander", "Espansione uscite"),
    0x17: ("Printer module", "Modulo stampante"),
    0x18: ("Hardwired keypad module", "Modulo tastiera cablata"),
    0x19: ("Audio alarm verification module", "Modulo verifica audio"),
    0x1A: ("Voice dialer", "Combinatore vocale"),
    0x1B: ("Modem", "Modem"),
    0x1C: ("Alternate communicator", "Comunicatore alternativo"),
    0xF0: ("All modules including panel", "Tutti i moduli e la centrale"),
    0xF1: ("Interface module", "Modulo interfaccia"),
    0xF2: ("IP communicator", "Comunicatore IP"),
}

TROUBLE_TYPES: dict[int, tuple[str, str]] = {
    0x00: ("All troubles", "Tutti i guasti"),
    0x01: ("Device tamper", "Sabotaggio dispositivo"),
    0x02: ("Device fault / internal siren fault", "Guasto dispositivo / sirena interna"),
    0x03: ("Device low battery", "Batteria dispositivo scarica"),
    0x04: ("Device delinquency", "Dispositivo non risponde"),
    0x05: ("Failure to communicate", "Mancata comunicazione"),
    0x06: ("GSIP receiver trouble", "Guasto ricevitore GSIP"),
    0x07: ("All receivers not available", "Nessun ricevitore disponibile"),
    0x08: ("All receivers supervision trouble", "Supervisione ricevitori"),
    0x09: ("Device AC trouble", "Mancanza rete dispositivo"),
    0x0A: ("Device low sensitivity", "Sensibilità dispositivo bassa"),
    0x0B: ("Device internal fault", "Guasto interno dispositivo"),
    0x0C: ("RF device not networked / external siren fault", "Dispositivo RF non in rete / sirena esterna"),
    0x20: ("System troubles overview", "Riepilogo guasti di sistema"),
    0x21: ("Service request", "Richiesta di assistenza"),
    0x22: ("Communications trouble", "Guasto comunicazioni"),
    0x30: ("Bell trouble", "Guasto sirena"),
    0x31: ("Power station output fault 1", "Guasto uscita alimentatore 1"),
    0x32: ("Power station output fault 2", "Guasto uscita alimentatore 2"),
    0x33: ("Power station output fault 3", "Guasto uscita alimentatore 3"),
    0x35: ("RF jam", "Disturbo RF"),
    0x37: ("Fire trouble", "Guasto antincendio"),
    0x38: ("CO trouble", "Guasto CO"),
    0x39: ("Ground fault", "Guasto di terra"),
    0x3A: ("Output fault", "Guasto uscita"),
    0x3B: ("Telephone line trouble", "Guasto linea telefonica"),
    0x3C: ("Printer offline", "Stampante offline"),
    0x3F: ("Time/date trouble", "Data/ora da impostare"),
    0x40: ("Configuration trouble", "Guasto configurazione"),
    0x41: ("Power station output low", "Uscita alimentatore bassa"),
    0x42: ("Power station output low", "Uscita alimentatore bassa"),
    0x43: ("Power station output low", "Uscita alimentatore bassa"),
    0x50: ("SIM lock", "SIM bloccata"),
    0x55: ("GSM trouble", "Guasto GSM"),
    0x60: ("Ethernet trouble", "Guasto Ethernet"),
    0x80: ("Module supervision trouble", "Supervisione modulo"),
    0x81: ("Module tamper", "Sabotaggio modulo"),
    0x84: ("Module AC trouble", "Mancanza rete modulo"),
    0x86: ("Module low battery", "Batteria modulo scarica"),
    0x87: ("Module battery missing", "Batteria modulo mancante"),
    0x88: ("Module battery charger trouble", "Guasto caricabatteria modulo"),
    0x8A: ("Module bus low voltage", "Tensione bus modulo bassa"),
    0x8C: ("Module AUX trouble", "Guasto AUX modulo"),
    0x8D: ("Firmware upgrade fault", "Errore aggiornamento firmware"),
    0x8E: ("Default code", "Codice di default"),
    0x8F: ("Module battery disconnected", "Batteria modulo scollegata"),
    0x90: ("GSM/GPRS network fault", "Guasto rete GSM/GPRS"),
    0x91: ("Absoluta server fault", "Guasto server Absoluta"),
    0x92: ("Duplicated PIN", "PIN duplicato"),
    0x93: ("Low input voltage", "Tensione di ingresso bassa"),
}


def describe_trouble(
    device_type: int | None,
    trouble_type: int | None,
    device_number: int | None,
    italian: bool,
) -> str:
    """e.g. "IP communicator: Communications trouble" (number added when not 0)."""
    idx = 1 if italian else 0
    device = (
        DEVICE_TYPES[device_type][idx]
        if device_type in DEVICE_TYPES
        else f"{'Dispositivo' if italian else 'Device'} 0x{device_type or 0:02X}"
    )
    trouble = (
        TROUBLE_TYPES[trouble_type][idx]
        if trouble_type in TROUBLE_TYPES
        else f"{'Guasto' if italian else 'Trouble'} 0x{trouble_type or 0:02X}"
    )
    if device_number:
        device += f" {device_number}"
    return f"{device}: {trouble}"
