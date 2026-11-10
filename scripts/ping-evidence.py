"""Parse the actual ping summary; 20% must never match a zero-loss check."""
import re


def zero_packet_loss(output):
    match=re.search(r'(?m)^\s*(\d+) packets transmitted,\s*(\d+) (?:packets )?received,[^\n]*?(\d+(?:\.\d+)?)% packet loss',output)
    return bool(match and int(match[1])>0 and int(match[1])==int(match[2]) and float(match[3])==0)
