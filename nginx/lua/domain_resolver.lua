-- domain_resolver.lua
-- Dynamic domain to upstream resolver dengan Redis caching
-- Optimized untuk high performance

local ok_redis, redis = pcall(require, "resty.redis")
local ok_http, http = pcall(require, "resty.http")
local ok_cjson, cjson = pcall(require, "cjson")

if not ok_redis then
    ngx.log(ngx.ERR, "Failed to load resty.redis: ", redis)
    return {}
end

if not ok_http then
    ngx.log(ngx.ERR, "Failed to load resty.http: ", http)
    return {}
end

if not ok_cjson then
    ngx.log(ngx.ERR, "Failed to load cjson: ", cjson)
    return {}
end

local _M = {}

-- Configuration
local REDIS_HOST = os.getenv("REDIS_HOST") or "redis"
local REDIS_PORT = os.getenv("REDIS_PORT") or 6379
local API_SERVER = os.getenv("API_SERVER") or "http://api-server:5000"
local CACHE_TTL = 300  -- 5 minutes cache TTL
local HEALTH_CHECK_INTERVAL = 30  -- seconds

-- Shared dictionaries
local domain_cache = ngx.shared.domain_cache
local upstream_cache = ngx.shared.upstream_cache
local stats_cache = ngx.shared.stats_cache

-- Utility functions
local function log_error(msg)
    ngx.log(ngx.ERR, "[DynamicProxy] ", msg)
end

local function log_info(msg)
    ngx.log(ngx.INFO, "[DynamicProxy] ", msg)
end

-- Redis connection dengan connection pooling
local function get_redis_connection()
    local red = redis:new()
    red:set_timeouts(1000, 1000, 1000)  -- 1 sec timeout
    
    local ok, err = red:connect(REDIS_HOST, REDIS_PORT)
    if not ok then
        log_error("Failed to connect to Redis: " .. (err or "unknown"))
        return nil
    end
    
    return red
end

-- Release Redis connection kembali ke pool
local function release_redis_connection(red)
    if red then
        local ok, err = red:set_keepalive(10000, 100)  -- 10 sec, max 100 connections
        if not ok then
            log_error("Failed to set Redis keepalive: " .. (err or "unknown"))
        end
    end
end

-- Get domain configuration dari cache atau Redis
local function get_domain_config(domain)
    -- Check local cache dulu (fastest)
    local cached = domain_cache:get(domain)
    if cached then
        local config = cjson.decode(cached)
        if config then
            return config
        end
    end
    
    -- Check Redis cache
    local red = get_redis_connection()
    if not red then
        return nil
    end
    
    local res, err = red:get("domain:" .. domain)
    release_redis_connection(red)
    
    if not res or res == ngx.null then
        log_info("Domain not found in cache: " .. domain)
        return nil
    end
    
    local config = cjson.decode(res)
    if config then
        -- Store ke local cache untuk request selanjutnya
        domain_cache:set(domain, res, CACHE_TTL)
        return config
    end
    
    return nil
end

-- Fallback: get domain config dari API server
local function fetch_domain_from_api(domain)
    local httpc = http.new()
    httpc:set_timeouts(2000, 2000, 5000)  -- connect, send, read timeout
    
    local res, err = httpc:request_uri(API_SERVER .. "/api/v1/domains/" .. domain, {
        method = "GET",
        headers = {
            ["Content-Type"] = "application/json",
        }
    })
    
    if not res then
        log_error("Failed to fetch domain config from API: " .. (err or "unknown"))
        return nil
    end
    
    if res.status == 200 then
        local config = cjson.decode(res.body)
        if config then
            -- Cache hasil ke Redis dan local cache
            local red = get_redis_connection()
            if red then
                red:setex("domain:" .. domain, CACHE_TTL, res.body)
                release_redis_connection(red)
            end
            domain_cache:set(domain, res.body, CACHE_TTL)
            return config
        end
    end
    
    return nil
end

-- Health check untuk upstream
local function check_upstream_health(upstream)
    local httpc = http.new()
    httpc:set_timeouts(1000, 1000, 3000)
    
    local health_url = "http://" .. upstream .. "/health"
    local res, err = httpc:request_uri(health_url, {
        method = "GET"
    })
    
    -- Jika ada /health endpoint dan return 200, upstream healthy
    if res and res.status == 200 then
        return true
    end
    
    -- Jika tidak ada /health, coba basic TCP check
    local sock = ngx.socket.tcp()
    sock:settimeouts(1000, 1000, 1000)
    
    local host, port = upstream:match("([^:]+):(%d+)")
    if not host or not port then
        return false
    end
    
    local ok, err = sock:connect(host, tonumber(port))
    sock:close()
    
    return ok ~= nil
end

-- Get healthy upstream dari list
local function get_healthy_upstream(upstreams)
    if not upstreams or #upstreams == 0 then
        return nil
    end
    
    -- Jika hanya 1 upstream, langsung return
    if #upstreams == 1 then
        return upstreams[1]
    end
    
    local healthy_upstreams = {}
    
    -- Check health status dari cache dulu
    for _, upstream in ipairs(upstreams) do
        local health_key = "health:" .. upstream
        local health_status = upstream_cache:get(health_key)
        
        if health_status == nil then
            -- Health status belum ada di cache, check sekarang
            local is_healthy = check_upstream_health(upstream)
            upstream_cache:set(health_key, is_healthy and "1" or "0", HEALTH_CHECK_INTERVAL)
            
            if is_healthy then
                table.insert(healthy_upstreams, upstream)
            end
        elseif health_status == "1" then
            table.insert(healthy_upstreams, upstream)
        end
    end
    
    -- Jika tidak ada yang healthy, return yang pertama sebagai fallback
    if #healthy_upstreams == 0 then
        log_error("No healthy upstreams available, using first upstream as fallback")
        return upstreams[1]
    end
    
    -- Simple round-robin selection
    local stats_key = "rr_counter:" .. table.concat(upstreams, ",")
    local counter = stats_cache:get(stats_key) or 0
    counter = (counter + 1) % #healthy_upstreams
    stats_cache:set(stats_key, counter, 3600)  -- 1 hour TTL
    
    return healthy_upstreams[counter + 1]
end

-- Update statistics
local function update_stats(domain, upstream, status)
    local stats_key = "stats:" .. domain .. ":" .. upstream
    local current_count = stats_cache:get(stats_key) or 0
    stats_cache:set(stats_key, current_count + 1, 86400)  -- 24 hours
end

-- Initialize worker
function _M.init_worker()
    -- Background timer untuk health check dan cleanup
    local delay = 30  -- 30 seconds
    
    local health_check = function(premature)
        if premature then
            return
        end
        
        log_info("Running background health checks")
        -- Background health check logic bisa ditambahkan di sini
        
        -- Schedule next check
        ngx.timer.at(delay, health_check)
    end
    
    -- Start background health check
    ngx.timer.at(delay, health_check)
end

-- Main function: resolve domain dan set upstream
function _M.resolve_and_proxy()
    local domain = ngx.var.host
    
    if not domain then
        log_error("No host header found")
        ngx.status = 400
        ngx.say("Bad Request: No host header")
        ngx.exit(400)
        return
    end
    
    -- Get domain configuration
    local config = get_domain_config(domain)
    
    -- Jika tidak ada di cache, coba fetch dari API
    if not config then
        config = fetch_domain_from_api(domain)
    end
    
    if not config then
        log_info("Domain not configured: " .. domain)
        -- Return 404 atau redirect ke default
        ngx.status = 404
        ngx.say("Domain not found: " .. domain)
        ngx.exit(404)
        return
    end
    
    -- Get healthy upstream
    local upstream = get_healthy_upstream(config.upstreams)
    
    if not upstream then
        log_error("No upstream available for domain: " .. domain)
        ngx.status = 503
        ngx.say("Service Temporarily Unavailable")
        ngx.exit(503)
        return
    end
    
    -- Set nginx variable untuk proxy_pass
    ngx.var.target_upstream = "http://" .. upstream
    
    -- Set additional headers jika ada di config
    if config.headers then
        for key, value in pairs(config.headers) do
            ngx.header[key] = value
        end
    end
    
    -- Update statistics
    update_stats(domain, upstream, "proxied")
    
    log_info("Proxying " .. domain .. " to " .. upstream)
    
    -- Set upstream untuk nginx proxy_pass
    ngx.ctx.upstream = upstream
end

-- Export statistics untuk monitoring
function _M.export_stats()
    local stats = {}
    
    -- Get semua keys dari stats cache
    local keys = stats_cache:get_keys()
    for _, key in ipairs(keys) do
        if string.match(key, "^stats:") then
            local count = stats_cache:get(key)
            stats[key] = count
        end
    end
    
    ngx.header.content_type = "application/json"
    ngx.say(cjson.encode(stats))
end

return _M