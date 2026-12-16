-- Wireshark dissector for RUDP version 2.
-- Its filters begin with nlrudp, because Wireshark has another protocol called rudp.
-- Use it with:  wireshark -X lua_script:tools/rudp.lua capture.pcapng

local rudp = Proto("nlrudp", "Reliable UDP (Network Protocol Simulator)")

local TYPES = {
  [1] = "OPEN", [2] = "ACCEPT", [3] = "DATA", [4] = "ACK", [5] = "FIN", [6] = "FINACK", [7] = "RESET",
}

local f = {
  magic = ProtoField.string("nlrudp.magic", "Magic"),
  version = ProtoField.uint8("nlrudp.version", "Version"),
  type = ProtoField.uint8("nlrudp.type", "Type", base.DEC, TYPES),
  session = ProtoField.uint32("nlrudp.session", "Session", base.HEX),
  seq = ProtoField.uint16("nlrudp.seq", "Sequence number"),
  length = ProtoField.uint16("nlrudp.length", "Payload length"),
  crc = ProtoField.uint32("nlrudp.crc", "CRC-32", base.HEX),
  window = ProtoField.uint16("nlrudp.window", "Window"),
  chunk = ProtoField.uint16("nlrudp.chunk", "Chunk size"),
  name = ProtoField.string("nlrudp.name", "File name"),
  size = ProtoField.uint64("nlrudp.size", "File size"),
  sha256 = ProtoField.bytes("nlrudp.sha256", "SHA-256"),
  bitmap = ProtoField.bytes("nlrudp.bitmap", "Later packets that arrived"),
  data = ProtoField.bytes("nlrudp.data", "File data"),
}
rudp.fields = f

function rudp.dissector(buffer, info, root)
  if buffer:len() < 16 or buffer(0, 2):string() ~= "RU" or buffer(2, 1):uint() ~= 2 then
    return 0
  end
  local kind, seq, length = buffer(3, 1):uint(), buffer(8, 2):uint(), buffer(10, 2):uint()
  local tree = root:add(rudp, buffer())
  info.cols.protocol = "RUDP"
  info.cols.info = string.format("%s seq=%d len=%d", TYPES[kind] or "unknown", seq, length)
  tree:add(f.magic, buffer(0, 2))
  tree:add(f.version, buffer(2, 1))
  tree:add(f.type, buffer(3, 1))
  tree:add(f.session, buffer(4, 4))
  tree:add(f.seq, buffer(8, 2))
  tree:add(f.length, buffer(10, 2))
  tree:add(f.crc, buffer(12, 4))
  if length == 0 or buffer:len() < 16 + length then
    return buffer:len()
  end
  local payload = buffer(16, length)
  if kind == 1 and length >= 4 then
    tree:add(f.window, payload(0, 2))
    tree:add(f.chunk, payload(2, 2))
    if length > 4 then tree:add(f.name, payload(4)) end
  elseif kind == 2 and length >= 12 then
    tree:add(f.window, payload(0, 2))
    tree:add(f.chunk, payload(2, 2))
    tree:add(f.size, payload(4, 8))
  elseif kind == 3 then
    tree:add(f.data, payload)
  elseif kind == 4 then
    tree:add(f.bitmap, payload)
  elseif kind == 5 and length >= 40 then
    tree:add(f.size, payload(0, 8))
    tree:add(f.sha256, payload(8, 32))
  end
  return buffer:len()
end

DissectorTable.get("udp.port"):add(7878, rudp)
