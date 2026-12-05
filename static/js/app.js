document.querySelectorAll('[data-dictionary-scope]').forEach((toggle) => {
  toggle.addEventListener('change', () => toggle.form.requestSubmit());
});

function refreshScrollFades() {
  document.querySelectorAll(".scroll-fade").forEach((el) => {
    const isScrollable = el.scrollWidth - el.clientWidth > 1;
    el.classList.toggle("is-scrollable", isScrollable);
  });
}

function setupSpawnMasonry() {
  const grids = Array.from(document.querySelectorAll(".spawn-grid"));
  if (!grids.length) return;

  let layoutFrame = 0;

  const layoutGrid = (grid) => {
    const cards = Array.from(grid.querySelectorAll(":scope > .spawn-card"));
    if (!cards.length) return;

    grid.classList.add("is-masonry");
    const styles = window.getComputedStyle(grid);
    const rowHeight = Number.parseFloat(styles.gridAutoRows) || 1;
    const verticalGap = Number.parseFloat(styles.columnGap) || 0;

    cards.forEach((card) => {
      const height = card.getBoundingClientRect().height;
      const rowSpan = Math.max(1, Math.ceil((height + verticalGap) / rowHeight));
      card.style.gridRowEnd = `span ${rowSpan}`;
    });
  };

  const scheduleLayout = () => {
    window.cancelAnimationFrame(layoutFrame);
    layoutFrame = window.requestAnimationFrame(() => {
      grids.forEach(layoutGrid);
    });
  };

  if ("ResizeObserver" in window) {
    const observer = new ResizeObserver(scheduleLayout);
    grids.forEach((grid) => {
      observer.observe(grid);
      grid.querySelectorAll(":scope > .spawn-card").forEach((card) => observer.observe(card));
    });
  }

  grids.forEach((grid) => {
    grid.addEventListener("toggle", scheduleLayout, true);
  });
  document.addEventListener("tabs:change", scheduleLayout);
  window.addEventListener("resize", scheduleLayout);
  window.addEventListener("load", scheduleLayout);
  if (document.fonts?.ready) {
    document.fonts.ready.then(scheduleLayout).catch(() => {});
  }
  scheduleLayout();
}

async function fetchSuggestions(query) {
  const url = `/api/search?q=${encodeURIComponent(query)}`;
  const response = await fetch(url);
  if (!response.ok) {
    return [];
  }
  return response.json();
}

function pickPreferredAnimation(animations, hint) {
  const list = Array.isArray(animations) ? animations.map((name) => String(name)).filter(Boolean) : [];
  if (!list.length) return "";
  const normalizedHint = (hint || "").toLowerCase();
  const idleAnimations = getEligibleIdleAnimations(list);
  const battleIdle = idleAnimations.find((name) => {
    const lower = String(name || "").toLowerCase();
    return lower.includes("battling") || lower.includes("battle");
  });
  if (normalizedHint.includes("idle") && idleAnimations.length) {
    return battleIdle || idleAnimations[0];
  }
  if (idleAnimations.length) {
    return battleIdle || idleAnimations[0];
  }
  const firstNonBlacklisted = list.find((name) => !isBlacklistedIdleAnimation(name));
  return firstNonBlacklisted || list[0];
}

function isBlacklistedIdleAnimation(name) {
  const lower = String(name || "").toLowerCase();
  return lower.includes("quirk") || lower.includes("blink");
}

function getEligibleIdleAnimations(animations) {
  if (!Array.isArray(animations) || !animations.length) return [];
  const out = [];
  const seen = new Set();
  animations.forEach((nameRaw) => {
    const name = String(nameRaw || "");
    const lower = name.toLowerCase();
    if (!lower.includes("idle")) return;
    if (isBlacklistedIdleAnimation(lower)) return;
    if (seen.has(lower)) return;
    seen.add(lower);
    out.push(name);
  });
  const priority = (name) => {
    const lower = name.toLowerCase();
    if (/battl(?:e|ing)/.test(lower)) return 0;
    if (/fly|air|hover/.test(lower)) return 1;
    if (/ground|stand/.test(lower)) return 2;
    return 3;
  };
  return out.sort((a, b) => priority(a) - priority(b));
}

function getModelViewerScene(viewer) {
  // Internal access is tied to the model-viewer version pinned in base.html.
  const sceneKey = Object.getOwnPropertySymbols(viewer).find((key) => key.description === "scene");
  return sceneKey ? viewer[sceneKey] : null;
}

function configureTextureInterpolation(viewer) {
  const groups = new Map();
  getModelViewerScene(viewer)?.traverse((object) => {
    if (!object.isMesh) return;
    for (const material of Array.isArray(object.material) ? object.material : [object.material]) {
      const animation = material?.userData?.cobblemonTextureAnimation;
      if (!animation || !material.map) continue;
      if (!groups.has(animation.group)) groups.set(animation.group, new Map());
      groups.get(animation.group).set(animation.frame, material);
    }
  });
  for (const frames of groups.values()) {
    for (const material of frames.values()) {
      const animation = material.userData.cobblemonTextureAnimation;
      const nextIndex = animation.loop
        ? (animation.frame + 1) % animation.count
        : Math.min(animation.frame + 1, animation.count - 1);
      const next = frames.get(nextIndex);
      if (!next || !Number.isFinite(animation.fps) || animation.fps <= 0) continue;
      if (material._cobblemonInterpolation) {
        material._cobblemonInterpolation.viewer = viewer;
        material._cobblemonInterpolation.next.value = next.map;
        continue;
      }
      const state = { viewer, blend: { value: 0 }, next: { value: next.map } };
      material._cobblemonInterpolation = state;
      const previousCompile = material.onBeforeCompile;
      const previousRender = material.onBeforeRender;
      const previousCacheKey = material.customProgramCacheKey;
      material.customProgramCacheKey = function () {
        return previousCacheKey.call(this) + '|cobblemon-texture-interpolation-v1';
      };
      material.onBeforeCompile = function (shader, renderer) {
        previousCompile.call(this, shader, renderer);
        shader.uniforms.cobblemonNextFrame = state.next;
        shader.uniforms.cobblemonFrameBlend = state.blend;
        shader.fragmentShader = `
          uniform sampler2D cobblemonNextFrame;
          uniform float cobblemonFrameBlend;
          vec3 cobblemonToSRGB(vec3 color) {
            return mix(12.92 * color, 1.055 * pow(max(color, vec3(0.0)), vec3(1.0 / 2.4)) - 0.055,
                       step(vec3(0.0031308), color));
          }
          vec3 cobblemonToLinear(vec3 color) {
            return mix(color / 12.92, pow((color + 0.055) / 1.055, vec3(2.4)),
                       step(vec3(0.04045), color));
          }
          vec4 cobblemonBlendFrames(vec4 current, vec4 next) {
            // Preserve edge colors when a texel fades to/from transparency.
            if (current.a == 0.0) current.rgb = next.rgb;
            if (next.a == 0.0) next.rgb = current.rgb;
            vec3 color = mix(cobblemonToSRGB(current.rgb), cobblemonToSRGB(next.rgb), cobblemonFrameBlend);
            return vec4(cobblemonToLinear(color), mix(current.a, next.a, cobblemonFrameBlend));
          }
        ` + shader.fragmentShader;
        shader.fragmentShader = shader.fragmentShader.replace('#include <map_fragment>', `
          #ifdef USE_MAP
            diffuseColor *= cobblemonBlendFrames(texture2D(map, vMapUv), texture2D(cobblemonNextFrame, vMapUv));
          #endif
        `).replace('#include <emissivemap_fragment>', `
          #ifdef USE_EMISSIVEMAP
            totalEmissiveRadiance *= cobblemonBlendFrames(texture2D(emissiveMap, vEmissiveMapUv),
              texture2D(cobblemonNextFrame, vEmissiveMapUv)).rgb;
          #endif
        `);
      };
      material.onBeforeRender = function (...args) {
        const position = Math.max(0, Number(state.viewer.currentTime) || 0) * animation.fps;
        state.blend.value = !animation.loop && position >= animation.count - 1
          ? 0 : position - Math.floor(position);
        previousRender.apply(this, args);
      };
      material.needsUpdate = true;
    }
  }
}

function getModelTextureTime(viewer) {
  // Mixer time advances across body-animation loops; action time wraps each loop.
  const time = getModelViewerScene(viewer)?.mixers?.[0]?.time;
  return Math.max(0, Number.isFinite(time) ? time : Number(viewer.currentTime) || 0);
}

function configureTextureScrolling(viewer) {
  const configured = new Set();
  getModelViewerScene(viewer)?.traverse((object) => {
    if (!object.isMesh) return;
    for (const material of Array.isArray(object.material) ? object.material : [object.material]) {
      const scrolling = material?.userData?.cobblemonTextureScroll;
      if (!scrolling || !material.map || configured.has(material)) continue;
      configured.add(material);
      if (material._cobblemonScroll) {
        material._cobblemonScroll.viewer = viewer;
        continue;
      }
      const state = { viewer, offset: { value: [0, 0] } };
      material._cobblemonScroll = state;
      const previousCompile = material.onBeforeCompile;
      const previousRender = material.onBeforeRender;
      const previousCacheKey = material.customProgramCacheKey;
      material.customProgramCacheKey = function () {
        return previousCacheKey.call(this) + '|cobblemon-texture-scroll-v1';
      };
      material.onBeforeCompile = function (shader, renderer) {
        previousCompile.call(this, shader, renderer);
        shader.uniforms.cobblemonScrollOffset = state.offset;
        shader.vertexShader = 'uniform vec2 cobblemonScrollOffset;\n' + shader.vertexShader;
        shader.vertexShader = shader.vertexShader.replace('#include <uv_vertex>', `
          #include <uv_vertex>
          #ifdef USE_MAP
            vMapUv += cobblemonScrollOffset;
          #endif
          #ifdef USE_EMISSIVEMAP
            vEmissiveMapUv += cobblemonScrollOffset;
          #endif
        `);
      };
      material.onBeforeRender = function (...args) {
        const time = getModelTextureTime(state.viewer);
        state.offset.value[0] = (time * scrolling.speedU) % 1;
        state.offset.value[1] = (time * scrolling.speedV) % 1;
        previousRender.apply(this, args);
      };
      material.needsUpdate = true;
    }
  });
}

function configureModelMaterials(viewer) {
  // Cobblemon's normal entityCutout pass culls back faces throughout the
  // model, including inverted outline shells. Override Blockbench's exported
  // doubleSided flag using the public material API. Translucent layers can
  // intentionally disable culling, so retain their exported settings.
  for (const material of viewer.model?.materials || []) {
    if (material.isLoaded && material.getAlphaMode() !== "BLEND" && material.getDoubleSided()) {
      material.setDoubleSided(false);
    }
  }
  // glTF BLEND disables depth writes in Three.js. Cobblemon enables them in
  // its culled layer pass, so a farther shell can otherwise wash out the core.
  // GLTFLoader copies the exporter's material extras into Three.js userData.
  getModelViewerScene(viewer)?.traverse((object) => {
    if (!object.isMesh) return;
    const materials = Array.isArray(object.material) ? object.material : [object.material];
    for (const material of materials) {
      const cutoff = material?.userData?.cobblemonBlendDepthCutoff;
      if (material?.transparent && Number.isFinite(cutoff)) {
        material.alphaTest = cutoff;
        material.depthWrite = true;
      }
    }
  });
  configureTextureInterpolation(viewer);
  configureTextureScrolling(viewer);
}

async function applyModelPlayback(viewer, mode) {
  const normalizedMode = (mode || "play").toLowerCase();
  const revision = (viewer._poseFrameRevision || 0) + 1;
  viewer._poseFrameRevision = revision;
  const isCurrent = () => viewer.isConnected && viewer._poseFrameRevision === revision;
  try {
    // Apply a complete idle pose, rather than freezing during the default
    // crossfade from the exported model pose. Keep it still while measuring.
    viewer.animationCrossfadeDuration = 0;
    viewer.pause();
    await viewer.updateComplete;
    if (!isCurrent()) return;
    viewer.play();
    viewer.pause();
    if (viewer.duration > 0) {
      viewer.currentTime = Math.min(0.25, viewer.duration / 2);
    }
    // The pinned renderer's public updateFraming refreshes the radius but
    // retains the original box center. Isolate access to its scene here so
    // both measurements use the posed vertices. Avoid a transform update:
    // model-viewer 4.3.1's transform handler also calls an inactive AR renderer.
    const scene = getModelViewerScene(viewer);
    if (typeof scene?.updateBoundingBox === "function") {
      scene.updateBoundingBox();
    }
    if (!isCurrent()) return;
    if (typeof viewer.updateFraming === "function") {
      await viewer.updateFraming();
      if (!isCurrent()) return;
      viewer.jumpCameraToGoal();
    }
  } catch {
    // Framing failure should not prevent the model from being displayed.
  } finally {
    if (isCurrent() && normalizedMode !== "paused") {
      try {
        viewer.play();
      } catch {
        // Retain the still pose if playback is unavailable.
      }
    }
  }
}

function cycleViewerIdleAnimation(controlsRoot, direction) {
  const state = controlsRoot && controlsRoot._modelAnimState;
  if (!state || !state.viewer || !Array.isArray(state.animations) || state.animations.length < 2) {
    return;
  }
  const len = state.animations.length;
  state.index = (state.index + direction + len) % len;
  state.viewer.animationName = state.animations[state.index];
  applyModelPlayback(state.viewer, state.mode);
}

function hideViewerIdleControls(viewer) {
  const controlsId = (viewer?.dataset?.modelControls || "").trim();
  if (!controlsId) return;
  const controlsRoot = document.getElementById(controlsId);
  if (!controlsRoot) return;
  controlsRoot.hidden = true;
  controlsRoot.setAttribute("aria-hidden", "true");
  controlsRoot.classList.remove("is-loading");
  controlsRoot._modelAnimState = null;
}

function primeViewerIdleControls(viewer) {
  const controlsId = (viewer?.dataset?.modelControls || "").trim();
  if (!controlsId) return;
  const controlsRoot = document.getElementById(controlsId);
  if (!controlsRoot) return;
  const prevBtn = controlsRoot.querySelector("[data-animation-prev]");
  const nextBtn = controlsRoot.querySelector("[data-animation-next]");
  if (!prevBtn || !nextBtn) return;

  controlsRoot.hidden = false;
  controlsRoot.setAttribute("aria-hidden", "false");
  controlsRoot.classList.add("is-loading");
  prevBtn.disabled = true;
  nextBtn.disabled = true;
}

function setupViewerIdleControls(viewer, idleAnimations, mode) {
  const controlsId = (viewer.dataset.modelControls || "").trim();
  if (!controlsId) return;

  const controlsRoot = document.getElementById(controlsId);
  if (!controlsRoot) return;

  const prevBtn = controlsRoot.querySelector("[data-animation-prev]");
  const nextBtn = controlsRoot.querySelector("[data-animation-next]");
  if (!prevBtn || !nextBtn) return;

  if (idleAnimations.length < 2) {
    hideViewerIdleControls(viewer);
    return;
  }

  let index = idleAnimations.findIndex((name) => name === viewer.animationName);
  if (index < 0) index = 0;

  controlsRoot._modelAnimState = {
    viewer,
    animations: idleAnimations,
    index,
    mode,
  };

  if (controlsRoot.dataset.animBound !== "1") {
    prevBtn.addEventListener("click", () => cycleViewerIdleAnimation(controlsRoot, -1));
    nextBtn.addEventListener("click", () => cycleViewerIdleAnimation(controlsRoot, 1));
    controlsRoot.dataset.animBound = "1";
  }

  prevBtn.disabled = false;
  nextBtn.disabled = false;
  controlsRoot.classList.remove("is-loading");
  controlsRoot.hidden = false;
  controlsRoot.setAttribute("aria-hidden", "false");
}

function fallbackModelViewerToPoster(modelEl) {
  const poster = modelEl.getAttribute("poster");
  if (!poster) return;
  const img = document.createElement("img");
  img.src = poster;
  img.alt = modelEl.getAttribute("alt") || "";
  img.loading = "lazy";
  img.decoding = "async";
  const shinyToggle = modelEl.closest(".entry-visual-panel")?.querySelector("[data-shiny-toggle]");
  if (shinyToggle) {
    shinyToggle.disabled = true;
    shinyToggle.title = "Shiny preview requires the 3D viewer";
  }
  modelEl.replaceWith(img);
}

function setupShinyToggles() {
  document.querySelectorAll("[data-shiny-toggle]").forEach((button) => {
    const panel = button.closest(".entry-visual-panel");
    const viewer = panel?.querySelector("model-viewer");
    if (!viewer || !viewer.dataset.shinyModelUrl || button.disabled) return;
    const status = panel.querySelector("[data-shiny-status]");
    let active = false;
    let pending = null;
    let restoring = false;
    let frame = null;

    const holdCurrentFrame = () => {
      if (!frame && viewer.loaded && typeof viewer.toDataURL === "function") {
        try {
          frame = document.createElement("img");
          frame.src = viewer.toDataURL("image/png");
          frame.className = "shiny-transition-frame";
          frame.alt = "";
          frame.setAttribute("aria-hidden", "true");
          viewer.parentElement.appendChild(frame);
        } catch {
          frame?.remove();
          frame = null;
        }
      }
      viewer.style.opacity = "0";
    };

    const showModel = (shiny) => {
      pending = shiny;
      button.disabled = true;
      holdCurrentFrame();
      viewer._poseFrameRevision = (viewer._poseFrameRevision || 0) + 1;
      viewer.setAttribute("aria-busy", "true");
      primeViewerIdleControls(viewer);
      viewer.setAttribute("src", shiny ? viewer.dataset.shinyModelUrl : viewer.dataset.regularModelUrl);
    };

    button.addEventListener("click", () => {
      if (pending !== null) return;
      restoring = false;
      if (status) status.textContent = "Loading preview…";
      showModel(!active);
    });

    viewer.addEventListener("model-preview-ready", () => {
      if (pending === null) return;
      active = pending;
      pending = null;
      button.disabled = false;
      button.setAttribute("aria-pressed", String(active));
      button.title = active ? "Show regular appearance" : "Show shiny appearance";
      viewer.removeAttribute("aria-busy");
      viewer.style.opacity = "";
      frame?.remove();
      frame = null;
      if (status) status.textContent = restoring ? "Could not change the preview. Previous appearance restored."
        : active ? "Shiny appearance." : "Regular appearance.";
    });

    viewer.addEventListener("error", () => {
      if (pending === null) return;
      if (restoring) {
        pending = null;
        viewer.removeAttribute("aria-busy");
        hideViewerIdleControls(viewer);
        if (status) status.textContent = "The model preview could not be loaded. Reload the page to try again.";
        return;
      }
      restoring = true;
      showModel(active);
    });
  });
}

function setupGridModelPreviews(viewers) {
  if (!viewers.length) return;
  const queue = new Set();
  const active = new Set();
  const completed = new Set();
  let observer;

  const pump = () => {
    for (const viewer of queue) {
      if (active.size >= 2) break;
      queue.delete(viewer);
      if (!viewer.isConnected || completed.has(viewer)) continue;
      active.add(viewer);
      viewer.setAttribute("src", viewer.dataset.modelSrc);
    }
  };

  const finish = (viewer) => {
    active.delete(viewer);
    completed.add(viewer);
    observer?.unobserve(viewer);
    pump();
  };

  viewers.forEach((viewer) => {
    viewer.addEventListener("model-preview-ready", async () => {
      if (!active.has(viewer)) return;
      try {
        // Let the posed, paused frame render before copying it. Removing the
        // viewer releases its scene instead of retaining every grid's 3D data.
        await new Promise((resolve) => window.requestAnimationFrame(() => window.requestAnimationFrame(resolve)));
        if (viewer.isConnected) {
          const image = document.createElement("img");
          image.src = viewer.toDataURL("image/png");
          image.alt = viewer.getAttribute("alt") || "";
          image.width = viewer.clientWidth;
          image.height = viewer.clientHeight;
          image.loading = "lazy";
          image.decoding = "async";
          image.dataset.modelPreview = viewer.dataset.modelSrc;
          viewer.replaceWith(image);
        }
      } catch {
        fallbackModelViewerToPoster(viewer);
      } finally {
        finish(viewer);
      }
    }, { once: true });
    viewer.addEventListener("error", () => {
      if (!active.has(viewer)) return;
      fallbackModelViewerToPoster(viewer);
      finish(viewer);
    }, { once: true });
  });

  if ("IntersectionObserver" in window) {
    observer = new window.IntersectionObserver((entries) => {
      entries.forEach(({ target, isIntersecting }) => {
        if (completed.has(target) || active.has(target)) return;
        if (isIntersecting) queue.add(target);
        else queue.delete(target);
      });
      pump();
    }, { rootMargin: "0px", threshold: 0.01 });
    viewers.forEach((viewer) => observer.observe(viewer));
  } else {
    // Older browsers still get bounded, viewport-only loading.
    const updateVisible = () => {
      viewers.forEach((viewer) => {
        if (completed.has(viewer) || active.has(viewer)) return;
        const bounds = viewer.getBoundingClientRect();
        if (bounds.bottom > 0 && bounds.top < window.innerHeight) queue.add(viewer);
        else queue.delete(viewer);
      });
      pump();
    };
    window.addEventListener("scroll", updateVisible, { passive: true });
    window.addEventListener("resize", updateVisible);
    updateVisible();
  }
}

function setupModelViewers() {
  const viewers = Array.from(document.querySelectorAll("model-viewer[data-model-play]"));
  if (!viewers.length) return;
  viewers.forEach((viewer) => primeViewerIdleControls(viewer));

  const configureViewer = (viewer) => {
    const applyAnimation = async () => {
      const source = viewer.getAttribute("src");
      configureModelMaterials(viewer);
      const availableAnimations = Array.isArray(viewer.availableAnimations)
        ? viewer.availableAnimations.map((name) => String(name)).filter(Boolean)
        : [];
      const idleAnimations = getEligibleIdleAnimations(availableAnimations);
      const preferred = pickPreferredAnimation(availableAnimations, viewer.dataset.modelAim || "idle");
      if (preferred) {
        viewer.animationName = preferred;
      }
      const mode = (viewer.dataset.modelPlay || "play").toLowerCase();
      setupViewerIdleControls(viewer, idleAnimations, mode);
      await applyModelPlayback(viewer, mode);
      if (!viewer.dataset.modelSrc) {
        await new Promise(resolve => window.requestAnimationFrame(() => window.requestAnimationFrame(resolve)));
      }
      if (viewer.isConnected && viewer.getAttribute("src") === source) {
        viewer.dispatchEvent(new Event("model-preview-ready"));
      }
    };

    viewer.addEventListener("load", applyAnimation);
    if (viewer.loaded) applyAnimation();
  };

  if (!(window.customElements && typeof customElements.whenDefined === "function")) {
    viewers.forEach((viewer) => {
      fallbackModelViewerToPoster(viewer);
      hideViewerIdleControls(viewer);
    });
    return;
  }

  const fallbackTimer = window.setTimeout(() => {
    if (!customElements.get("model-viewer")) {
      viewers.forEach((viewer) => {
        fallbackModelViewerToPoster(viewer);
        hideViewerIdleControls(viewer);
      });
      refreshScrollFades();
    }
  }, 1800);

  customElements.whenDefined("model-viewer").then(() => {
    window.clearTimeout(fallbackTimer);
    viewers.forEach((viewer) => configureViewer(viewer));
    const gridViewers = viewers.filter((viewer) => viewer.dataset.modelSrc && viewer.isConnected);
    if (gridViewers.length) {
      customElements.get("model-viewer").modelCacheSize = 2;
      setupGridModelPreviews(gridViewers);
    }
  });
}

function renderSuggestions(items, suggestionBox) {
  if (!suggestionBox) return;

  if (!items.length) {
    suggestionBox.innerHTML = "";
    return;
  }

  suggestionBox.innerHTML = items
    .map((item) => {
      const types = item.type_2 ? `${item.type_1} / ${item.type_2}` : item.type_1;
      const speciesLabel = item.species_display_name || item.species_name;
      const formLabel = item.form_is_base ? "" : ` (${item.form_name})`;
      return `
        <div class="suggestion-item">
          <a href="/dex/${item.entry_slug}">
            <strong>${speciesLabel}</strong>${formLabel} - #${item.dex_number} - ${types}
          </a>
        </div>
      `;
    })
    .join("");
}

document.querySelectorAll("input[data-live-search-target]").forEach((searchInput) => {
  const targetId = searchInput.dataset.liveSearchTarget || "";
  const suggestionBox = targetId ? document.getElementById(targetId) : null;
  if (!suggestionBox) return;

  let timer = null;
  searchInput.addEventListener("input", () => {
    clearTimeout(timer);
    const value = searchInput.value.trim();
    if (!value) {
      suggestionBox.innerHTML = "";
      return;
    }

    timer = setTimeout(async () => {
      const results = await fetchSuggestions(value);
      renderSuggestions(results, suggestionBox);
    }, 150);
  });
});

function updateComboPickerState(picker) {
  const boxes = Array.from(picker.querySelectorAll('input[type="checkbox"]'));
  const checked = boxes.filter((box) => box.checked);
  const maxSelected = Number.parseInt(picker.dataset.maxSelected || "", 10);
  const count = picker.querySelector("[data-picker-count]");
  if (count) {
    count.textContent = checked.length ? String(checked.length) : "Any";
  }
  if (Number.isFinite(maxSelected) && maxSelected > 0) {
    boxes.forEach((box) => {
      box.disabled = !box.checked && checked.length >= maxSelected;
    });
  }
}

document.querySelectorAll("[data-combo-picker]").forEach((picker) => {
  const search = picker.querySelector("[data-option-filter]");
  const options = Array.from(picker.querySelectorAll("[data-option-label]"));
  const boxes = Array.from(picker.querySelectorAll('input[type="checkbox"]'));

  if (search) {
    search.addEventListener("input", () => {
      const needle = search.value.trim().toLowerCase();
      options.forEach((option) => {
        const label = option.dataset.optionLabel || "";
        option.hidden = Boolean(needle) && !label.includes(needle);
      });
    });
  }

  boxes.forEach((box) => {
    box.addEventListener("change", () => updateComboPickerState(picker));
  });

  updateComboPickerState(picker);
});

document.querySelectorAll("[data-move-picker]").forEach((picker) => {
  const methods = picker.closest("form")?.querySelector("[data-move-method-filters]");
  if (!methods) return;
  const boxes = Array.from(picker.querySelectorAll('input[name="move"]'));
  const syncMethods = () => {
    methods.hidden = !boxes.some((box) => box.checked);
  };
  boxes.forEach((box) => box.addEventListener("change", syncMethods));
  syncMethods();
});

document.addEventListener("click", (event) => {
  document.querySelectorAll("[data-combo-picker][open]").forEach((picker) => {
    if (!picker.contains(event.target)) {
      picker.open = false;
    }
  });
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  document.querySelectorAll("[data-combo-picker][open]").forEach((picker) => {
    picker.open = false;
  });
});

document.querySelectorAll("[data-browse-filters]").forEach((filters) => {
  const storageKey = "browse-filters-open";
  try {
    const saved = localStorage.getItem(storageKey);
    if (saved !== null && !filters.hasAttribute("data-force-open")) filters.open = saved === "true";
  } catch {
    // The native disclosure still works when browser storage is unavailable.
  }
  const saveState = () => {
    try {
      localStorage.setItem(storageKey, String(filters.open));
    } catch {
      // Storage can be disabled by browser privacy settings.
    }
  };
  filters.addEventListener("toggle", saveState);
  filters.closest("form")?.addEventListener("submit", saveState);
});

[
  ["[data-sightings-filters]", "browse-sightings-filters-open"],
  ["[data-stats-filters]", "browse-stats-filters-open"],
].forEach(([selector, storageKey]) => {
  document.querySelectorAll(selector).forEach((filters) => {
    try {
      const saved = localStorage.getItem(storageKey);
      if (saved !== null && !filters.hasAttribute("data-force-open")) filters.open = saved === "true";
    } catch {
      // Native disclosure remains usable without storage.
    }
    const saveState = () => {
      try {
        localStorage.setItem(storageKey, String(filters.open));
      } catch {
        // Browser privacy settings can disable storage.
      }
    };
    filters.addEventListener("toggle", saveState);
    filters.closest("form")?.addEventListener("submit", saveState);
  });
});

document.querySelectorAll("[data-stat-range]").forEach((rangeRoot) => {
  const minInput = rangeRoot.querySelector("[data-range-min]");
  const maxInput = rangeRoot.querySelector("[data-range-max]");
  const minNumber = rangeRoot.querySelector("[data-range-min-number]");
  const maxNumber = rangeRoot.querySelector("[data-range-max-number]");
  const rangePair = rangeRoot.querySelector(".range-pair");
  if (!minInput || !maxInput) return;
  const ceiling = Number(maxInput.max);
  const floor = Number(minInput.min);

  const clampStatValue = (value, fallback) => {
    const parsed = Number.parseInt(String(value || ""), 10);
    if (!Number.isFinite(parsed)) return fallback;
    return Math.max(floor, Math.min(ceiling, parsed));
  };

  const activate = (input) => {
    minInput.classList.toggle("is-active-range", input === minInput);
    maxInput.classList.toggle("is-active-range", input === maxInput);
  };

  const sync = (changed) => {
    let minValue = clampStatValue(changed === minNumber ? minNumber.value : minInput.value, floor);
    let maxValue = clampStatValue(changed === maxNumber ? maxNumber.value : maxInput.value, ceiling);
    if (minValue > maxValue) {
      if (changed === minInput || changed === minNumber) {
        maxValue = minValue;
      } else {
        minValue = maxValue;
      }
    }
    minInput.value = String(minValue);
    maxInput.value = String(maxValue);
    if (minNumber) minNumber.value = String(minValue);
    if (maxNumber) maxNumber.value = String(maxValue);
    if (rangePair) {
      rangePair.style.setProperty("--min-pct", `${((minValue - floor) / (ceiling - floor)) * 100}%`);
      rangePair.style.setProperty("--max-pct", `${((maxValue - floor) / (ceiling - floor)) * 100}%`);
    }
    if (changed === minInput || changed === minNumber) {
      activate(minInput);
    } else if (changed === maxInput || changed === maxNumber) {
      activate(maxInput);
    }
  };

  minInput.addEventListener("input", () => sync(minInput));
  maxInput.addEventListener("input", () => sync(maxInput));
  minInput.addEventListener("pointerdown", () => activate(minInput));
  maxInput.addEventListener("pointerdown", () => activate(maxInput));
  minInput.addEventListener("focus", () => activate(minInput));
  maxInput.addEventListener("focus", () => activate(maxInput));
  [minNumber, maxNumber].filter(Boolean).forEach((input) => {
    input.addEventListener("blur", () => sync(input));
    input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      sync(input);
    });
  });
  rangeRoot.closest("form")?.addEventListener("submit", () => {
    const active = document.activeElement;
    if (active === minNumber || active === maxNumber) sync(active);
  });
  sync(null);
});

document.querySelectorAll(".region-filter-chip input").forEach((box) => {
  box.addEventListener("change", () => {
    const label = box.closest(".region-filter-chip");
    if (label) {
      label.classList.toggle("is-active", box.checked);
    }
  });
});

function submitSortForm(input) {
  const form = input.closest("[data-combo-search-form]");
  if (!form) return;
  if (typeof form.requestSubmit === "function") {
    form.requestSubmit();
  } else {
    form.submit();
  }
}

document.querySelectorAll('input[name="sort"]').forEach((input) => {
  input.addEventListener("change", () => submitSortForm(input));
});

document.querySelectorAll("[data-sort-direction-toggle]").forEach((toggle) => {
  const input = toggle.querySelector('input[name="sort_dir"]');
  const label = toggle.querySelector("[data-sort-direction-label]");
  if (!input || !label) return;

  const syncLabel = () => {
    label.textContent = input.checked ? "Descending" : "Ascending";
  };

  input.addEventListener("change", () => {
    syncLabel();
    submitSortForm(input);
  });
  syncLabel();
});

document.querySelectorAll("[data-combo-search-form]").forEach((form) => {
  form.addEventListener("submit", () => {
    form.querySelectorAll("[data-stat-range]").forEach((rangeRoot) => {
      const minInput = rangeRoot.querySelector("[data-range-min]");
      const maxInput = rangeRoot.querySelector("[data-range-max]");
      if (!minInput || !maxInput) return;
      if (minInput.value === minInput.min && maxInput.value === maxInput.max) {
        minInput.disabled = true;
        maxInput.disabled = true;
      }
    });
  });
});

document.querySelectorAll("[data-moves-tabs]").forEach((tabsRoot) => {
  const buttons = Array.from(tabsRoot.querySelectorAll(".moves-tab-btn"));
  if (!buttons.length) return;

  const panelContainer = tabsRoot.nextElementSibling;
  if (!panelContainer) return;

  const panels = Array.from(panelContainer.querySelectorAll(".moves-tab-panel"));

  const activate = (targetId) => {
    buttons.forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.tabTarget === targetId);
    });
    panels.forEach((panel) => {
      panel.classList.toggle("is-active", panel.id === targetId);
    });
    requestAnimationFrame(refreshScrollFades);
  };

  buttons.forEach((btn) => {
    btn.addEventListener("click", () => activate(btn.dataset.tabTarget));
  });

  const first = buttons[0].dataset.tabTarget;
  if (first) activate(first);
});

document.querySelectorAll("[data-tab-group]").forEach((tabsRoot) => {
  const buttons = Array.from(tabsRoot.querySelectorAll("[data-tab-target]"));
  if (!buttons.length) return;

  const panelContainer = tabsRoot.nextElementSibling;
  if (!panelContainer) return;

  const panels = Array.from(panelContainer.querySelectorAll(".tab-panel"));

  const activate = (targetId) => {
    buttons.forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.tabTarget === targetId);
    });
    panels.forEach((panel) => {
      panel.classList.toggle("is-active", panel.id === targetId);
    });
    tabsRoot.dispatchEvent(new CustomEvent("tabs:change", { bubbles: true }));
    requestAnimationFrame(refreshScrollFades);
  };

  buttons.forEach((btn) => {
    btn.addEventListener("click", () => activate(btn.dataset.tabTarget));
  });

  const first = buttons[0].dataset.tabTarget;
  if (first) activate(first);
});

document.querySelectorAll(".type-pill").forEach((pill) => {
  pill.addEventListener("click", (event) => {
    if (pill.closest("[data-combo-search-form]")) return;
    const typeName = pill.querySelector(".type-name")?.textContent?.trim();
    if (!typeName || typeName === "-") return;
    event.preventDefault();
    event.stopPropagation();
    window.location.href = `/browse?q=${encodeURIComponent(typeName)}&scope=type`;
  });
});

const scopeAll = document.querySelector('input[name="scope"][value="all"]');
const scopeSpecific = Array.from(document.querySelectorAll('input[name="scope"]')).filter(
  (el) => el.value !== "all"
);

if (scopeAll && scopeSpecific.length) {
  scopeAll.addEventListener("change", () => {
    if (scopeAll.checked) {
      scopeSpecific.forEach((el) => {
        el.checked = false;
      });
    }
  });

  scopeSpecific.forEach((el) => {
    el.addEventListener("change", () => {
      const anySpecific = scopeSpecific.some((x) => x.checked);
      if (anySpecific) {
        scopeAll.checked = false;
      } else {
        scopeAll.checked = true;
      }
    });
  });
}

const copyLinkButton = document.querySelector("[data-copy-link-btn]");
const copyFeedback = document.querySelector("[data-copy-feedback]");
const copyDialog = document.querySelector("[data-copy-dialog]");

async function copyTextToClipboard(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Retain the local copy fallback when browser permissions block the API.
    }
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.focus();
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  document.body.removeChild(area);
  return ok;
}

if (copyLinkButton) {
  copyDialog?.addEventListener("close", () => copyLinkButton.focus());
  copyLinkButton.addEventListener("click", async () => {
    const url = copyLinkButton.dataset.copyUrl || window.location.href;
    const ok = await copyTextToClipboard(url);
    if (copyDialog && typeof copyDialog.showModal === "function") {
      copyDialog.dataset.copyState = ok ? "success" : "error";
      copyDialog.querySelector("[data-copy-dialog-message]").textContent = ok
        ? "Copied to clipboard!" : "Could not copy the link.";
      copyDialog.querySelector("[data-copy-dialog-detail]").textContent = ok
        ? "The link to this Pokémon is ready to share." : "Please copy the address from your browser.";
      if (!copyDialog.open) copyDialog.showModal();
    }
    if (copyFeedback) {
      copyFeedback.textContent = ok ? "Copied." : "Copy failed.";
      window.setTimeout(() => {
        if (copyFeedback.textContent === "Copied." || copyFeedback.textContent === "Copy failed.") {
          copyFeedback.textContent = "";
        }
      }, 1600);
    }
  });
}

window.addEventListener("resize", refreshScrollFades);
window.addEventListener("load", refreshScrollFades);
refreshScrollFades();
setupShinyToggles();
setupModelViewers();
setupSpawnMasonry();
