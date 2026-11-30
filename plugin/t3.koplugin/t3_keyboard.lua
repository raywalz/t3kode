--[[
An iPhone-style on-screen keyboard for T3's text boxes.

Four rows of taller keys instead of KOReader's five: the letters, then 123 / space /
return. The 123 key opens the numbers and punctuation page, and #+= on that page the
rest of the symbols, as on iOS. Shift lasts for one letter; tap it twice (or hold it)
for caps lock. In prose boxes (replies), the first letter of a sentence is capitalized
and two spaces make ". ". Swipe left or right on the space bar to move the cursor.
Holding a letter shows its accents. Holding backspace deletes a letter at a time,
then a word at a time, until you let go. A swipe on a letter or on backspace counts
as a tap (a sloppy tap on e-ink often reads as a swipe), not KOReader's alternate
characters or word deletes.

Only T3's boxes use it; the rest of KOReader keeps its own keyboard.
--]]

local Blitbuffer = require("ffi/blitbuffer")
local Device = require("device")
local InputText = require("ui/widget/inputtext")
local Size = require("ui/size")
local UIManager = require("ui/uimanager")
local VirtualKeyboard = require("ui/widget/virtualkeyboard")
local time = require("ui/time")
local p = require("ui/data/keyboardlayouts/keypopup/en_popup")
local Screen = Device.screen

-- KOReader's keyboard glyphs (private-use characters in its bundled symbol font):
-- U+ED35 shift, U+E76D backspace.
local SHIFT, BACKSPACE = "\238\180\181", "\238\157\173"
local LAYOUT_NAME = "t3_ios_keyboard"

--- A letter's popup without its corner hint (iOS keys show just the letter).
local function plain(popup)
    local copy = {}
    for k, v in pairs(popup) do copy[k] = v end
    copy.alt_label = nil
    return copy
end

-- Layers, as KOReader numbers them: 1 shifted letters, 2 letters, 3 #+=, 4 123.
local function row(letters, sym, num)
    local keys = {}
    for i = 1, #letters do
        local c = letters:sub(i, i)
        -- The popup tables give each letter its accents on hold.
        table.insert(keys, { plain(p["_" .. c:upper() .. "_"]), plain(p["_" .. c .. "_"]), sym[i], num[i] })
    end
    return keys
end

local function layered(labels, o)
    o = o or {}
    for layer = 1, 4 do o[layer] = { label = labels[layer] } end
    return o
end

local function buildLayout()
    local keys = {
        row("qwertyuiop",
            { "[", "]", "{", "}", "#", "%", "^", "*", "+", "=" },
            { "1", "2", "3", "4", "5", "6", "7", "8", "9", "0" }),
        row("asdfghjkl",
            { "_", "\\", "|", "~", "<", ">", "$", "€", "£" },
            { "-", "/", ":", ";", "(", ")", "&", "@", "\"" }),
        row("zxcvbnm",
            { ".", ",", "?", "!", "'", "°", "…" },
            { ".", ",", "?", "!", "'", "`", "*" }),
        {
            layered({ "123", "123", "ABC", "ABC" }, { t3_role = "mode", width = 2.5 }),
            layered({ "space", "space", "space", "space" }, { t3_role = "space", width = 5 }),
            layered({ "return", "return", "return", "return" }, { t3_role = "return", width = 2.5 }),
        },
    }
    table.insert(keys[3], 1, layered({ SHIFT, SHIFT, "123", "#+=" }, { t3_role = "shift", width = 1.5 }))
    table.insert(keys[3], { label = BACKSPACE, t3_role = "backspace", width = 1.5 })
    return {
        min_layer = 1,
        max_layer = 4,
        -- Our keys switch layers themselves (see addKeys); KOReader's own handling stays off.
        shiftmode_keys = {},
        symbolmode_keys = {},
        utf8mode_keys = {},
        keys = keys,
    }
end

local IosKeyboard = VirtualKeyboard:extend{
    name = "T3Keyboard",
    lang_to_keyboard_layout = { t3 = LAYOUT_NAME },
    caps = false, -- caps lock
    prose = false, -- capitalize sentences, two spaces make ". "
}

function IosKeyboard:getKeyboardLayout()
    return "t3"
end

-- No layout switching from here: the globe key isn't on this keyboard.
function IosKeyboard:setKeyboardLayout() end

function IosKeyboard:init()
    package.loaded["ui/data/keyboardlayouts/" .. LAYOUT_NAME] = buildLayout()
    VirtualKeyboard.init(self)
    package.loaded["ui/data/keyboardlayouts/" .. LAYOUT_NAME] = nil
    -- Taller keys than KOReader's (64 per row), as iOS's are; still a shorter keyboard.
    local row_height = G_reader_settings:isTrue("keyboard_key_compact") and 58 or 78
    self.height = Screen:scaleBySize(row_height * #self.KEYS)
    self:initLayer(self.keyboard_layer)
end

function IosKeyboard:addKeys()
    -- KOReader shows the caps-lock glyph on shift when shift isn't to be released.
    self.release_shift = not self.caps
    VirtualKeyboard.addKeys(self)
    local letters = not self.symbolmode
    for i, keys in ipairs(self.layout) do
        for j, key in ipairs(keys) do
            local role = self.KEYS[i][j].t3_role
            local frame = key[1]
            frame.radius = Size.radius.default
            if not role then
                -- A swipe types the key, as a tap would.
                key.swipe_callback = key.callback and function() key.callback() end
            else
                -- Function keys are gray, as on iOS; shift goes white while it's on.
                local on = role == "shift" and letters and self.shiftmode
                frame.background = on and Blitbuffer.COLOR_WHITE or Blitbuffer.COLOR_GRAY_D
                self:wireKey(key, role)
            end
        end
    end
end

function IosKeyboard:wireKey(key, role)
    key.hold_cb_is_popup = nil
    key.swipe_callback = nil
    key.hold_callback = nil
    if role == "backspace" then
        key.callback = function() self:delChar() end
        key.swipe_callback = key.callback
        key.hold_callback = function() self:startRepeat() end
    elseif role == "shift" then
        key.skiptap = true -- the whole keyboard redraws
        key.callback = function() self:tapShift() end
        key.hold_callback = function()
            if self.symbolmode then return end
            -- The keyboard is rebuilt, so the lift lands on the new shift key: it ignores it.
            self.held_shift = true
            self:setCaps(true)
        end
        if self.held_shift then
            key.ignore_key_release = true
            self.held_shift = nil
        end
    elseif role == "mode" then
        key.skiptap = true
        key.callback = function()
            self.symbolmode = not self.symbolmode
            self.shiftmode = false
            if not self.symbolmode then self.shiftmode = self:wantShift() end
            self:redraw()
        end
    elseif role == "space" then
        key.callback = function() self:space() end
        key.swipe_callback = function(ges)
            if ges.direction == "west" then
                self:leftChar()
            elseif ges.direction == "east" then
                self:rightChar()
            end
            self:syncShift()
        end
    elseif role == "return" then
        key.callback = function() self:addChar("\n") end
    end
end

-- Our keys set the layer themselves; this stops KOReader's letter keys releasing shift.
function IosKeyboard:setLayer() end

--- Holding backspace: a letter at a time, then (after about 1.5 s) a word at a time,
--- as on iOS, until the finger lifts (see handleEvent).
function IosKeyboard:startRepeat()
    self:stopRepeat()
    local count = 0
    local tick
    tick = function()
        if self.repeat_tick ~= tick then return end
        count = count + 1
        local _chars, pos = self:before()
        if pos <= 1 then return self:stopRepeat() end
        if count > 12 then self:delWord(true) else self:delChar() end
        UIManager:scheduleIn(count > 12 and 0.35 or 0.12, tick)
    end
    self.repeat_tick = tick
    tick()
end

function IosKeyboard:stopRepeat()
    if self.repeat_tick then
        UIManager:unschedule(self.repeat_tick)
        self.repeat_tick = nil
    end
end

-- While backspace repeats, any touch ends it, wherever the finger lifts: the lift is
-- swallowed, so it doesn't land as a tap on backspace or the key it slid onto.
-- A finger wobbling while it holds is a hold_pan, and doesn't stop it.
local HOLDING = { hold = true, hold_pan = true }
function IosKeyboard:handleEvent(event)
    local ges = event.handler == "onGesture" and event.args and event.args[1]
    if self.repeat_tick and ges and not HOLDING[ges.ges] then
        self:stopRepeat()
        if ges.ges == "hold_release" or ges.ges == "pan_release" then return true end
    end
    return VirtualKeyboard.handleEvent(self, event)
end

function IosKeyboard:onCloseWidget()
    self:stopRepeat()
    return VirtualKeyboard.onCloseWidget(self)
end

function IosKeyboard:redraw()
    self:initLayer()
    self:_refresh(false)
end

function IosKeyboard:setCaps(on)
    self.caps = on
    self.shiftmode = on
    self:redraw()
end

function IosKeyboard:tapShift()
    if self.symbolmode then -- 123 <-> #+=
        self.shiftmode = not self.shiftmode
        return self:redraw()
    end
    -- A second tap soon after the first is caps lock (even when shift came on by itself
    -- at a sentence's start); e-ink is slow to redraw, so be generous.
    local now = time.now()
    local quick = self.shift_at and now - self.shift_at < time.ms(800)
    self.shift_at = now
    if self.caps then
        self.shift_at = nil
        return self:setCaps(false)
    elseif quick then
        self.shift_at = nil
        return self:setCaps(true)
    end
    self.shiftmode = not self.shiftmode
    self:redraw()
end

--- The text before the cursor, as a list of characters, and the cursor's position.
function IosKeyboard:before()
    local box = self.inputbox
    local chars = box and box.charlist or {}
    return chars, math.min(box and box.charpos or #chars + 1, #chars + 1)
end

--- Whether the next letter should be a capital: at the start of the text, a line, or a sentence.
function IosKeyboard:wantShift()
    if self.caps then return true end
    if not self.prose then return false end
    local chars, pos = self:before()
    local i, spaced = pos - 1, false
    while i >= 1 and chars[i] == " " do
        i, spaced = i - 1, true
    end
    if i < 1 or chars[i] == "\n" then return true end
    return spaced and (chars[i] == "." or chars[i] == "!" or chars[i] == "?")
end

function IosKeyboard:syncShift()
    if self.symbolmode then return end
    local want = self:wantShift()
    if want ~= self.shiftmode then
        self.shiftmode = want
        self:redraw()
    end
end

function IosKeyboard:space()
    local chars, pos = self:before()
    local prev, before = chars[pos - 1], chars[pos - 2]
    if self.prose and self.last_space and prev == " " and before and before:match("[%w%)%]\"'”’]") then
        -- Two spaces after a word: ". ", as on iOS.
        self.inputbox:delChar()
        self.inputbox:addChars(". ")
        self.last_space = false
    else
        self.inputbox:addChars(" ")
        self.last_space = true
    end
    if self.symbolmode then -- a space on 123 goes back to the letters
        self.symbolmode, self.shiftmode = false, false
        self.shiftmode = self:wantShift()
        return self:redraw()
    end
    self:syncShift()
end

function IosKeyboard:addChar(key)
    self.last_space = false
    VirtualKeyboard.addChar(self, key)
    if self.symbolmode and key == "'" then -- as iOS does, for "don't"
        self.symbolmode = false
        self.shiftmode = self:wantShift()
        return self:redraw()
    end
    self:syncShift()
end

function IosKeyboard:delChar()
    self.last_space = false
    VirtualKeyboard.delChar(self)
    self:syncShift()
end

function IosKeyboard:delWord(left)
    VirtualKeyboard.delWord(self, left)
    self:syncShift()
end

function IosKeyboard:delToStartOfLine()
    VirtualKeyboard.delToStartOfLine(self)
    self:syncShift()
end

function IosKeyboard:showKeyboard(...)
    -- The box may open with text in it: start on the right case for the cursor.
    if not self.symbolmode then
        local want = self:wantShift()
        if want ~= self.shiftmode then
            self.shiftmode = want
            self:initLayer()
        end
    end
    return VirtualKeyboard.showKeyboard(self, ...)
end

--- A text box with this keyboard. InputDialog{inputtext_class = Keyboard.InputText, t3_prose = true}
--- for a reply box (sentence capitals, ". " on double space).
local T3InputText = InputText:extend{}

function T3InputText:initKeyboard()
    self.key_events = {}
    self.keyboard = IosKeyboard:new{
        keyboard_layer = self.input_type == "number" and 4 or 2,
        inputbox = self,
        prose = self.parent and self.parent.t3_prose or false,
    }
end

return {
    Keyboard = IosKeyboard,
    InputText = T3InputText,
}
