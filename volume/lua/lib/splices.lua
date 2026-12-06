-- AI-generated

local function trim(s)
   return s:match("^%s*(.-)%s*$")
end


local function unquote(s)
   s = trim(s)

   if s:sub(1, 1) == '"' and s:sub(-1) == '"' then
      return s:sub(2, -2)
   end

   return s
end


local function splice_interaction_marker(require_interaction)
   if not require_interaction then
      return nil
   end

   -- ["testdoor:1"] -> S1
   local testdoor = require_interaction:match('testdoor:(%d+)')
   if testdoor then
      return "S" .. testdoor
   end

   -- ["switch"] -> E
   if require_interaction:match('"switch"') then
      return "E"
   end

   return nil
end


local function splice_direction(objective)
   -- Position objectives use a single arrow; velocity uses a double arrow.
   local arrows = {
      ["min-x"] = "<", ["max-x"] = ">",
      ["min-y"] = "^", ["max-y"] = "v",
      ["min-vx"] = "<<", ["max-vx"] = ">>",
      ["min-vy"] = "^^", ["max-vy"] = "vv"
   }

   return arrows[objective]
end


-- Parse one spatial region written as XMIN:XMAX,YMIN:YMAX.
local function parse_spatial_region(value)
   if not value or value == "" then
      return nil
   end

   local x1, x2, y1, y2 = value:match(
      "^%s*([%-%d%.]+)%s*:%s*([%-%d%.]+)%s*,%s*" ..
      "([%-%d%.]+)%s*:%s*([%-%d%.]+)%s*$"
   )

   x1 = tonumber(x1)
   x2 = tonumber(x2)
   y1 = tonumber(y1)
   y2 = tonumber(y2)

   if not x1 or not x2 or not y1 or not y2 then
      return nil
   end

   return {
      x1 = x1,
      x2 = x2,
      y1 = y1,
      y2 = y2
   }
end


-- `require_jump_string` contains complete TOML lines when a splice is created
-- interactively, e.g.:
-- require-jump-region = "500:550,210:250"
-- require-jump-frames = "420:428"
local function parse_require_jump_text(value)
   if not value or value == "" then
      return nil, nil
   end

   local region_value =
      value:match('require[-_]jump[-_]region%s*=%s*"([^"]+)"') or
      value:match("require[-_]jump[-_]region%s*=%s*'([^']+)'")

   local frames =
      value:match('require[-_]jump[-_]frames%s*=%s*"([^"]+)"') or
      value:match("require[-_]jump[-_]frames%s*=%s*'([^']+)'")

   return parse_spatial_region(region_value), frames
end


local function parse_toml_string_array(value)
   local items = {}

   if not value then
      return items
   end

   for item in value:gmatch('"([^"]+)"') do
      items[item] = true
   end

   return items
end


local function read_multi_splice_routes(level_path)
   local routes = {
      main = {},
      alt = {}
   }

   local file = io.open(level_path .. "/multi-splicer.toml", "r")
   if not file then
      return routes
   end
   print("Found multi-splicer file")

   local in_multi_splicer = false

   for line in file:lines() do
      local section = line:match("^%s*%[([^%]]+)%]%s*$")

      if section then
         in_multi_splicer = section == "multi-splicer"
      elseif in_multi_splicer and not line:match("^%s*#") then
         local key, value = line:match("^%s*([%w_-]+)%s*=%s*(.-)%s*$")

         if key == "splice-files" then
            routes.main = parse_toml_string_array(value)
            print("Found main route")
         elseif key == "alt-route" then
            routes.alt = parse_toml_string_array(value)
            print("Found alt route")
         end
      end
   end

   file:close()
   return routes
end


-- Return the point where a line from the rectangle centre toward (tx, ty)
-- meets the rectangle edge. Used to keep connector lines short and outside
-- the interiors of the two rectangles.
local function rectangle_edge_towards(rect, tx, ty)
   local cx = (rect.x1 + rect.x2) / 2
   local cy = (rect.y1 + rect.y2) / 2
   local dx = tx - cx
   local dy = ty - cy

   if dx == 0 and dy == 0 then
      return cx, cy
   end

   local scale_x = math.huge
   local scale_y = math.huge

   if dx ~= 0 then
      scale_x = ((rect.x2 - rect.x1) / 2) / math.abs(dx)
   end

   if dy ~= 0 then
      scale_y = ((rect.y2 - rect.y1) / 2) / math.abs(dy)
   end

   local scale = math.min(scale_x, scale_y)
   return cx + dx * scale, cy + dy * scale
end


function read_splice_files()
   splice_regions = {}
   print("reading splices file")

   local level_path = splice_files_path .. "/" .. level
   local multi_splice_routes = read_multi_splice_routes(level_path)

   -- Standard Lua has no directory-listing API, so use find to enumerate
   -- the splice files in this level directory.
   local files = io.popen(
      'find "' .. level_path .. '" -maxdepth 1 -type f \\( -name "*.txt" -o -name "*.toml" \\) -print 2>/dev/null'
   )

   if files == nil then
      return
   end

   for filename in files:lines() do
      local file = io.open(filename, "r")

      if file then
         local config = {}

         for line in file:lines() do
            -- Ignore full-line comments.
            if not line:match("^%s*#") then
               local key, value = line:match(
                  "^%s*([%w_-]+)%s*=%s*(.-)%s*$"
               )

               if key and value then
                  -- Treat foo-bar and foo_bar identically.
                  key = key:gsub("-", "_")
                  config[key] = unquote(value)
               end
            end
         end

         file:close()

         -- Keep the filename for the label even if target_frame differs.
         local splice_name = filename:match("([^/]+)%.%w+$")
            or filename:match("([^/]+)$")
         local splice_frame = tonumber(config.target_frame) or tonumber(splice_name)

         print("Found splice file ", splice_name)

         -- Only files with a target_region have drawable rectangles.
         if config.target_region then
            local x1, x2, y1, y2 = config.target_region:match(
               "^%s*([%-%d%.]+)%s*:%s*([%-%d%.]+)%s*,%s*" ..
               "([%-%d%.]+)%s*:%s*([%-%d%.]+)%s*$"
            )

            x1 = tonumber(x1)
            x2 = tonumber(x2)
            y1 = tonumber(y1)
            y2 = tonumber(y2)

            if x1 and x2 and y1 and y2 then
               -- Missing search means window search.
               local search = (config.search == "population") and "population" or "windows"

               -- Population earliest-arrival uses secondary_objective.
               -- Window searches commonly use objective directly.
               local direction_objective = config.secondary_objective

               if not direction_objective and search ~= "population" then
                  direction_objective = config.objective
               end

               local route = nil
               -- Main route wins if a splice is listed in both arrays.
               if multi_splice_routes.main[splice_name] then
                  route = "main"
               elseif multi_splice_routes.alt[splice_name] then
                  route = "alt"
               end

               local region = {
                  name = splice_name,
                  frame = splice_frame,
                  x1 = x1,
                  x2 = x2,
                  y1 = y1,
                  y2 = y2,
                  search = search,
                  direction = splice_direction(direction_objective),
                  interaction = splice_interaction_marker(config.require_interaction),
                  jump_region = parse_spatial_region(config.require_jump_region),
                  jump_frames = config.require_jump_frames,
                  route = route
               }

               -- Preserve numeric frame keys where possible, so a newly
               -- created splice won't be reinserted by the existing S handler.
               -- Distinct files sharing a target frame are kept separately.
               local key = splice_frame or filename
               if splice_regions[key] ~= nil then
                  key = filename
               end
               splice_regions[key] = region
            end
         end
      end
   end

   files:close()
end

function display_splices()
   for splice_key, region in pairs(splice_regions) do
      -- Backward-compatible with newly created regions that still use "P"/"W".
      local population = region.search == "population" or region.search == "P"
      local color = population and rgb(255, 0, 0) or rgb(0, 0, 255)
      local thickness = 1

      -- Highlight splices referenced by multi-splice.toml.
      -- Main route: green. Alternate route: orange.
      if region.route == "alt" then
         color = rgb(255, 0, 255)
         -- thickness = 2
      elseif region.route == "main" then
         color = rgb(255, 255, 255)
         -- thickness = 2
      end

      gui.rectangle(
         region.x1,
         region.y1,
         region.x2 - region.x1,
         region.y2 - region.y1,
         thickness,
         color
      )

      -- Display the source filename without its .txt / .toml extension.
      -- The fallback also handles regions inserted by the existing S handler.
      gui.text(
         region.x1 + 1,
         region.y1 - 12,
         region.name or tostring(splice_key),
         color,
         0, 0, 12
      )

      -- Direction arrow on the corresponding side of the rectangle.
      if region.direction then
         local direction = region.direction
         local middle_x = (region.x1 + region.x2) / 2
         local middle_y = (region.y1 + region.y2) / 2
         local text_x
         local text_y

         if direction == "<" or direction == "<<" then
            text_x = region.x1 + 2
            text_y = middle_y - 6

         elseif direction == ">" or direction == ">>" then
            text_x = region.x2 - (direction == ">>" and 16 or 8)
            text_y = middle_y - 6

         elseif direction == "^" then
            text_x = middle_x - 4
            text_y = region.y1 + 1

         elseif direction == "v" then
            text_x = middle_x - 4
            text_y = region.y2 - 12

         elseif direction == "^^" then
            -- Stack vertical speed arrows rather than writing "^^" side by side.
            text_x = middle_x - 4
            gui.text(text_x, region.y1 + 1, "^", color, 0, 0, 12)
            gui.text(text_x, region.y1 + 11, "^", color, 0, 0, 12)

         elseif direction == "vv" then
            text_x = middle_x - 4
            gui.text(text_x, region.y2 - 22, "v", color, 0, 0, 12)
            gui.text(text_x, region.y2 - 12, "v", color, 0, 0, 12)
         end

         -- Horizontal arrows and single vertical position arrows.
         if text_x and text_y then
            gui.text(text_x, text_y, direction, color, 0, 0, 12)
         end
      end

      -- Draw the require-jump region in orange and link it to the
      -- target region belonging to the same splice.
      if region.jump_region then
         local jump_color = rgb(255, 165, 0)
         local jump_region = region.jump_region

         local target_center_x = (region.x1 + region.x2) / 2
         local target_center_y = (region.y1 + region.y2) / 2
         local jump_center_x = (jump_region.x1 + jump_region.x2) / 2
         local jump_center_y = (jump_region.y1 + jump_region.y2) / 2

         -- Connect edge-to-edge rather than centre-to-centre.
         local target_link_x, target_link_y = rectangle_edge_towards(
            region, jump_center_x, jump_center_y
         )
         local jump_link_x, jump_link_y = rectangle_edge_towards(
            jump_region, target_center_x, target_center_y
         )

         gui.line(
            target_link_x, target_link_y,
            jump_link_x, jump_link_y,
            jump_color
         )

         gui.rectangle(
            jump_region.x1,
            jump_region.y1,
            jump_region.x2 - jump_region.x1,
            jump_region.y2 - jump_region.y1,
            1,
            jump_color
         )

         -- Show the frame range associated with the jump requirement.
         if region.jump_frames then
            gui.text(
               jump_region.x1 + 1,
               jump_region.y1 - 12,
               region.jump_frames,
               jump_color,
               0, 0, 12
            )
         end
      end

      -- Required interaction in the upper-right corner: S1, S2, ... or E.
      if region.interaction then
         local text_width = #region.interaction * 7

         gui.text(
            region.x2 - text_width - 2,
            region.y1 + 1,
            region.interaction,
            color,
            0, 0, 12
         )
      end
   end

   if clean_splices_region_markers then
      splice_regions = {}
   end
end


local splice_modes = {
   s = {},
   w = {},
   s0 = {},
   s1 = {},
   s2 = {},
   s3 = {},
   s4 = {},
   s5 = {},
   s6 = {},
   S = {},

   r = {objective = "max-x",  arrow = ">"},
   R = {objective = "max-vx", arrow = ">>"},

   l = {objective = "min-x",  arrow = "<"},
   L = {objective = "min-vx", arrow = "<<"},

   u = {objective = "min-y",  arrow = "^"},
   U = {objective = "min-vy", arrow = "^^"},

   d = {objective = "max-y",  arrow = "v"},
   D = {objective = "max-vy", arrow = "vv"}
}


local function find_previous_splice(current_frame)
   local previous = 0

   for key, region in pairs(splice_regions) do
      -- Support both frame-number and filename-based table keys.
      local frame = region.frame or tonumber(key)

      if frame and frame < current_frame and frame > previous then
         previous = frame
      end
   end

   return previous
end


function create_splice_file(key)
   local mode = splice_modes[key]
   assert(mode, "Unknown splice key: " .. tostring(key))

   local f_ig = movie.currentFrame() - space_frame
   local level_path = splice_files_path .. "/" .. level
   os.execute('mkdir -p "' .. level_path .. '"')

   local x, y = get_player_position()
   if input.getKey(KEY_b) ~= 0 then
      best_position = get_best_run_position()
      x = best_position.x
      y = best_position.y
      input.setKey(KEY_b, 0)
   elseif input.getKey(KEY_g) ~= 0 then
      ghost_tas_position = get_ghost_tas_position()
      x = ghost_tas_position.x
      y = ghost_tas_position.y
      input.setKey(KEY_g, 0)
   end
   local x_int = math.floor(x + 0.5)
   local y_int = math.floor(y + 0.5)

   local x1 = x_int - splice_region_size_big
   local x2 = x_int + splice_region_size_big
   local y1 = y_int - splice_region_size_big
   local y2 = y_int + splice_region_size_big

   if key == 'r' or key == 'R' then
      x1 = x_int
      x2 = x_int + 2 * splice_region_size_small
   elseif key == 'l' or key == 'L' then
      x1 = x_int - 2 * splice_region_size_small
      x2 = x_int
   elseif key == 'u' or key == 'U' then
      y1 = y_int - 2 * splice_region_size_small
      y2 = y_int
   elseif key == 'd' or key == 'D' then
      y1 = y_int
      y2 = y_int + 2 * splice_region_size_small
   elseif key == 'S' then
      x1 = x_int - splice_region_size_small
      x2 = x_int + splice_region_size_small
      y1 = y_int - splice_region_size_small
      y2 = y_int + splice_region_size_small
   end

   local previous_frame = find_previous_splice(f_ig)

   local target_prev = math.max(
      0,
      previous_frame - splice_prev_range_prior_frames
   )

   -- Uncomment and set the secondary objective according to the key.
   local secondary_objective = "# secondary_objective = \"max-vx\""

   if mode.objective then
      secondary_objective = string.format(
         'secondary_objective = "%s"',
         mode.objective
      )
   end

   local simulate_enemies = "false"
   if input.getKey(KEY_e) ~= 0 then
      simulate_enemies = "true"
      input.setKey(KEY_e, 0)
   end

   local interactions = {}

   if input.getKey(KEY_W) ~= 0 then
      table.insert(interactions, '"switch"')
      input.setKey(KEY_W, 0)
   end

   local require_jump = ""
   if input.getKey(KEY_t) ~= 0 then
      require_jump = require_jump_string
      input.setKey(KEY_t, 0)
   end

   local vx_window = ""
   local vy_window = ""
   if input.getKey(KEY_V) ~= 0 then
      vx_window = 'vx-window = "-20:0"'
      input.setKey(KEY_V, 0)
   end
   if input.getKey(KEY_X) ~= 0 then
      vx_window = 'vx-window = "0:20"'
      input.setKey(KEY_X, 0)
   end
   if input.getKey(KEY_Y) ~= 0 then
      vy_window = 'vy-window = "-20:0"'
      input.setKey(KEY_Y, 0)
   end
   if input.getKey(KEY_Z) ~= 0 then
      vy_window = 'vy-window = "0:20"'
      input.setKey(KEY_Z, 0)
   end

   local interaction_keys = {
      { KEY_0, "testdoor:0" },
      { KEY_1, "testdoor:1" },
      { KEY_2, "testdoor:2" },
      { KEY_3, "testdoor:3" },
      { KEY_4, "testdoor:4" },
      { KEY_5, "testdoor:5" },
      { KEY_6, "testdoor:6" },
   }

   for _, interaction in ipairs(interaction_keys) do
      local key = interaction[1]
      local value = interaction[2]

      if input.getKey(key) ~= 0 then
         table.insert(interactions, '"' .. value .. '"')
         input.setKey(key, 0)
      end
   end

   local require_interaction

   if #interactions > 0 then
      require_interaction =
         "require-interaction = [" .. table.concat(interactions, ", ") .. "]"
   else
      require_interaction = '# require-interaction = ["testdoor:0"]'
   end

   local objective = tostring(f_ig)
   local objective_string = string.format([[
objective = "earliest-arrival"
target_region = "%d:%d,%d:%d"]],
         x1, x2, y1, y2
)
   if key == "w"
      or key == "s0"
      or key == "s1"
      or key == "s2"
      or key == "s3"
      or key == "s4"
      or key == "s5"
      or key == "s6"
   then
      local target_object = "switch"
      if key == "w" then
         target_object = "switch"
         objective = "switch"
      elseif key == "s0" then
         target_object = "testdoor:0"
         objective = "switch0"
      elseif key == "s1" then
         target_object = "testdoor:1"
         objective = "switch1"
      elseif key == "s2" then
         target_object = "testdoor:2"
         objective = "switch2"
      elseif key == "s3" then
         target_object = "testdoor:3"
         objective = "switch3"
      elseif key == "s4" then
         target_object = "testdoor:4"
         objective = "switch4"
      elseif key == "s5" then
         target_object = "testdoor:5"
         objective = "switch5"
      elseif key == "s6" then
         target_object = "testdoor:6"
         objective = "switch6"
      end
      objective_string = string.format([[
objective = "earliest-interaction"
target-object = "%s"]], target_object
      )
   end

   -- here
   local filename = level_path .. "/" .. tostring(objective) .. ".txt"
   local file = io.open(filename, "r")

   if file == nil then
      file = assert(io.open(filename, "w"))

      file:write(string.format([[
[local]
search = "population"
target_frame = %d
range = "%d:%d"
simulate-enemies = %s
%s
%s
%s
%s
%s
%s
]],
         f_ig + 10,
         target_prev, f_ig + 10,
         simulate_enemies,
         objective_string,
         secondary_objective,
         require_interaction,
         require_jump,
         vx_window,
         vy_window
      ))

      print("Created splice file ", f_ig)
   end

   file:close()
   -- It would be better to run the container with a regular user (if
   -- possible for libTAS) but for now we use this easy solution
   os.execute('chown 1000:1000 -- "' .. level_path .. "/" .. objective .. ".txt" .. '"')

   if f_ig > prev_splice then
      prev_splice = f_ig
   end

   if splice_regions[f_ig] == nil then
      local jump_region, jump_frames = parse_require_jump_text(require_jump)

      splice_regions[f_ig] = {
         name = tostring(f_ig),
         frame = f_ig,
         x1 = x1,
         x2 = x2,
         y1 = y1,
         y2 = y2,
         search = "population",
         direction = mode.arrow,
         interaction = nil,
         jump_region = jump_region,
         jump_frames = jump_frames
      }
   end
end

