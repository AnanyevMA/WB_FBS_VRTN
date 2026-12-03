/**
 * WB FBS Manager — CryptoPro CAdES Browser Integration
 * Подписание документов УКЭП (КриптоПро) в браузере.
 *
 * NOTE: isCryptoProAvailable and cryptoProCerts are declared in state.js (loaded first).
 * Do NOT redeclare them here with let/const — it causes SyntaxError and kills this entire file.
 */

/**
 * Update visual plugin badges across the app
 */
function updatePluginBadges(status, text) {
    const badges = ['sellerCertPluginBadge', 'batchSigningPluginBadge'];
    badges.forEach(id => {
        const el = document.getElementById(id);
        if (!el) return;
        if (status === 'success') {
            el.style.background = 'rgba(16, 185, 129, 0.15)';
            el.style.color = '#10b981';
            el.style.borderColor = 'rgba(16, 185, 129, 0.3)';
            el.innerText = text || '🟢 КриптоПро активен';
        } else if (status === 'warning') {
            el.style.background = 'rgba(245, 158, 11, 0.15)';
            el.style.color = '#f59e0b';
            el.style.borderColor = 'rgba(245, 158, 11, 0.3)';
            el.innerText = text || '⚠️ Нет сертификатов';
        } else if (status === 'loading') {
            el.style.background = 'rgba(59, 130, 246, 0.15)';
            el.style.color = '#60a5fa';
            el.style.borderColor = 'rgba(59, 130, 246, 0.3)';
            el.innerText = text || '⏳ Подключение...';
        } else {
            el.style.background = 'rgba(239, 68, 68, 0.15)';
            el.style.color = '#f87171';
            el.style.borderColor = 'rgba(239, 68, 68, 0.3)';
            el.innerText = text || '❌ Плагин не найден';
        }
    });
}

/**
 * Initialize CryptoPro extension
 */
async function initCryptoProPlugin() {
    try {
        if (window.cadesplugin) {
            await checkPluginLoaded();
        } else {
            let tries = 0;
            const interval = setInterval(async () => {
                tries++;
                if (window.cadesplugin || tries > 30) {
                    clearInterval(interval);
                    await checkPluginLoaded();
                }
            }, 100);
        }
    } catch (e) {
        console.debug("CryptoPro init note:", e);
    }
}

async function checkPluginLoaded() {
    updatePluginBadges('loading', '⏳ Сканирование ЭЦП...');
    if (!window.cadesplugin) {
        isCryptoProAvailable = false;
        updatePluginBadges('error', '❌ Плагин не найден');
        return false;
    }
    try {
        await window.cadesplugin;
        const certs = await loadCryptoProCerts();
        if (certs && certs.length > 0) {
            isCryptoProAvailable = true;
            updatePluginBadges('success', `🟢 ЭЦП готова (${certs.length})`);
            return true;
        } else {
            isCryptoProAvailable = true;
            updatePluginBadges('warning', '⚠️ Хранилище пусто');
            return false;
        }
    } catch (err) {
        console.warn("CryptoPro:", err && err.message ? err.message : err);
        isCryptoProAvailable = false;
        updatePluginBadges('error', '❌ Ошибка плагина');
        return false;
    }
}

/**
 * Human-readable text of a CryptoPro plugin error (with its hex code when the plugin gives one)
 */
function cadesErrorText(e) {
    try {
        if (window.cadesplugin && typeof window.cadesplugin.getLastError === 'function') {
            const text = window.cadesplugin.getLastError(e);
            if (text) return String(text);
        }
    } catch (_) {}
    return (e && e.message) ? e.message : String(e);
}

// Personal store first, then certificates read straight from the key containers on connected tokens
// (a token certificate that was never installed into "Личные" is only visible there)
const CADES_STORE_KINDS = ['my', 'container'];
const CADES_STORE_LABELS = { my: 'хранилище «Личные»', container: 'контейнеры на токенах' };

async function openCadesStore(kind) {
    const p = window.cadesplugin;
    const oStore = await p.CreateObjectAsync("CAdESCOM.Store");
    if (kind === 'container') {
        await oStore.Open(p.CADESCOM_CONTAINER_STORE !== undefined ? p.CADESCOM_CONTAINER_STORE : 100);
    } else {
        await oStore.Open(
            p.CAPICOM_CURRENT_USER_STORE !== undefined ? p.CAPICOM_CURRENT_USER_STORE : 2,
            p.CAPICOM_MY_STORE !== undefined ? p.CAPICOM_MY_STORE : "My",
            p.CAPICOM_STORE_OPEN_MAXIMUM_ALLOWED !== undefined ? p.CAPICOM_STORE_OPEN_MAXIMUM_ALLOWED : 2
        );
    }
    return oStore;
}

async function closeCadesStore(oStore) {
    if (!oStore) return;
    try { await oStore.Close(); } catch (_) {}
}

/**
 * Find a certificate by SHA1 thumbprint in the personal store or on connected tokens.
 * Returns { cert, store }: the caller closes the store with closeCadesStore() after signing.
 */
async function findCadesCertificate(thumbprint) {
    const p = window.cadesplugin;
    if (!p) throw new Error("Плагин КриптоПро недоступен для создания подписи");
    await p;
    const errors = [];
    for (const kind of CADES_STORE_KINDS) {
        let oStore = null;
        try {
            oStore = await openCadesStore(kind);
            const certs = await oStore.Certificates;
            const found = await certs.Find(p.CAPICOM_CERTIFICATE_FIND_SHA1_HASH, thumbprint);
            if ((await found.Count) > 0) {
                return { cert: await found.Item(1), store: oStore };
            }
        } catch (e) {
            errors.push(`${CADES_STORE_LABELS[kind]}: ${cadesErrorText(e)}`);
        }
        await closeCadesStore(oStore);
    }
    const details = errors.length ? ` (${errors.join('; ')})` : '';
    throw new Error(`Сертификат с отпечатком ${thumbprint} не найден ни в хранилище «Личные», ни на подключённых токенах${details}`);
}

/**
 * Attached CAdES-BES signature (used for the GIS MT auth challenge)
 */
async function signAttachedWithCades(thumbprint, content) {
    const { cert, store } = await findCadesCertificate(thumbprint);
    try {
        const oSigner = await window.cadesplugin.CreateObjectAsync("CAdESCOM.CPSigner");
        await oSigner.propset_Certificate(cert);

        const oSignedData = await window.cadesplugin.CreateObjectAsync("CAdESCOM.CadesSignedData");
        await oSignedData.propset_Content(content);

        return await oSignedData.SignCades(oSigner, window.cadesplugin.CADESCOM_CADES_BES, false);
    } finally {
        await closeCadesStore(store);
    }
}

async function readCadesCertInfo(cert) {
    let subjectName = "";
    let validTo = "";
    let validFrom = "";
    let thumbprint = "";

    try { subjectName = await cert.SubjectName; } catch (e) {}
    if (!subjectName) { try { subjectName = await cert.get_SubjectName(); } catch (e) {} }

    try { validTo = await cert.ValidToDate; } catch (e) {}
    if (!validTo) { try { validTo = await cert.get_ValidToDate(); } catch (e) {} }

    try { validFrom = await cert.ValidFromDate; } catch (e) {}
    if (!validFrom) { try { validFrom = await cert.get_ValidFromDate(); } catch (e) {} }

    try { thumbprint = await cert.Thumbprint; } catch (e) {}
    if (!thumbprint) { try { thumbprint = await cert.get_Thumbprint(); } catch (e) {} }

    if (!thumbprint) return null;
    subjectName = subjectName || "";

    let cn = subjectName;
    const cnMatch = subjectName.match(/CN=([^,]+)/);
    if (cnMatch) cn = cnMatch[1];
    let inn = '';
    const innMatch = subjectName.match(/ИНН=([^,]+)/) || subjectName.match(/ИНН ЮЛ=([^,]+)/) || subjectName.match(/INN=([^,]+)/);
    if (innMatch) inn = innMatch[1];

    return {
        thumbprint: String(thumbprint).toUpperCase(),
        subject: cn || 'Сертификат УКЭП',
        inn: inn,
        validTo: validTo,
        validFrom: validFrom,
        rawSubject: subjectName,
        isExpired: validTo ? (new Date(validTo).getTime() < Date.now()) : false
    };
}

/**
 * Load certificates from the personal store (CurrentUser\My) and from key containers on connected tokens.
 * Throws when the plugin is missing or not responding, or when no store could be read,
 * so the UI shows the real cause instead of an empty store.
 */
async function loadCryptoProCerts() {
    if (!window.cadesplugin) {
        cryptoProCerts = [];
        throw new Error("Плагин КриптоПро ЭЦП Browser plug-in не найден в браузере. Проверьте, что расширение установлено и включено.");
    }

    try {
        await window.cadesplugin;
    } catch (e) {
        cryptoProCerts = [];
        throw new Error(`Плагин КриптоПро не отвечает: ${cadesErrorText(e)}`);
    }

    const byThumb = new Map();
    const errors = [];

    for (const kind of CADES_STORE_KINDS) {
        let oStore = null;
        try {
            oStore = await openCadesStore(kind);
            const certs = await oStore.Certificates;
            const count = await certs.Count;
            for (let i = 1; i <= count; i++) {
                try {
                    const info = await readCadesCertInfo(await certs.Item(i));
                    if (info && !byThumb.has(info.thumbprint)) {
                        byThumb.set(info.thumbprint, { ...info, store: kind });
                    }
                } catch (ce) {
                    console.debug("Error inspecting cert item:", ce);
                }
            }
        } catch (e) {
            const text = `${CADES_STORE_LABELS[kind]}: ${cadesErrorText(e)}`;
            errors.push(text);
            console.warn("CryptoPro store read failed —", text);
        }
        await closeCadesStore(oStore);
    }

    const results = Array.from(byThumb.values());

    // Sort: valid certificates first (newest expiration date first), expired certificates last
    results.sort((a, b) => {
        if (a.isExpired !== b.isExpired) {
            return a.isExpired ? 1 : -1;
        }
        const timeA = a.validTo ? new Date(a.validTo).getTime() : 0;
        const timeB = b.validTo ? new Date(b.validTo).getTime() : 0;
        return timeB - timeA;
    });

    cryptoProCerts = results;

    if (results.length === 0 && errors.length > 0) {
        throw new Error(`Не удалось прочитать сертификаты: ${errors.join('; ')}`);
    }
    return results;
}

/**
 * Populate UI select elements with available certificates
 */
async function populateCertificatesDropdown(customTargetId = null, userTriggered = false) {
    const select = customTargetId ? document.getElementById(customTargetId) : null;
    const sellerCertSelect = document.getElementById('seller_cert_select');
    const batchCertSelect = document.getElementById('batchCertSelect');

    const updateOptions = (html) => {
        if (select) select.innerHTML = html;
        if (sellerCertSelect && !customTargetId) sellerCertSelect.innerHTML = html;
        if (batchCertSelect && !customTargetId) batchCertSelect.innerHTML = html;
    };

    updateOptions('<option value="">⏳ Поиск сертификатов в хранилище...</option>');
    updatePluginBadges('loading', '⏳ Сканирование...');

    try {
        const certs = await loadCryptoProCerts();

        if (!certs || certs.length === 0) {
            updatePluginBadges('warning', '⚠️ Нет сертификатов');
            updateOptions('<option value="">-- Сертификатов нет ни в «Личных», ни на токенах --</option>');
            if (userTriggered) {
                showToast('КриптоПро', 'Плагин работает, но сертификатов нет ни в хранилище «Личные», ни на подключённых токенах. Проверьте, что токен (Рутокен/USB) вставлен и виден в «Инструментах КриптоПро».', 'warning');
            }
            return;
        }

        const validCerts = certs.filter(c => !c.isExpired);
        const validCount = validCerts.length;
        if (validCount > 0) {
            updatePluginBadges('success', `🟢 ЭЦП готова (${validCount})`);
        } else {
            updatePluginBadges('warning', `⚠️ Все сертификаты истекли (${certs.length})`);
        }
        
        const defaultOption = '<option value="">-- Выберите сертификат УКЭП --</option>';
        const optionsHtml = defaultOption + certs.map(cert => {
            const dateStr = cert.validTo ? new Date(cert.validTo).toLocaleDateString('ru-RU') : '';
            if (cert.isExpired) {
                return `<option value="${cert.thumbprint}" style="color: #ef4444;" data-expired="1">⚠️ [ИСТЁК ${dateStr}] ${cert.subject} ${cert.inn ? `(ИНН: ${cert.inn})` : ''}</option>`;
            } else {
                return `<option value="${cert.thumbprint}" style="color: #10b981;" data-expired="0">🟢 ${cert.subject} ${cert.inn ? `(ИНН: ${cert.inn})` : ''} — действует до ${dateStr}</option>`;
            }
        }).join('');

        updateOptions(optionsHtml);

        // Smart auto-selection:
        // 1. Try seller's configured thumbprint (if not expired)
        // 2. Otherwise pick first valid (non-expired) cert
        // 3. Never auto-select an expired cert (keep placeholder if all expired)
        const activeSeller = (typeof currentSellersList !== 'undefined' && currentSellersList)
            ? currentSellersList.find(s => String(s.id) === String(typeof currentSellerId !== 'undefined' ? currentSellerId : ''))
            : null;
        const configuredThumb = (activeSeller?.cryptopro_cert_thumbprint || activeSeller?.cz_cert_path || '').trim().toUpperCase();

        const findBestThumb = () => {
            if (configuredThumb) {
                const match = certs.find(c => c.thumbprint === configuredThumb && !c.isExpired);
                if (match) return match.thumbprint;
            }
            const firstValid = certs.find(c => !c.isExpired);
            return firstValid ? firstValid.thumbprint : '';
        };

        const preferredThumb = findBestThumb();

        const applySmartSelection = (targetSelect) => {
            if (!targetSelect || targetSelect.options.length <= 1) return;
            if (preferredThumb) {
                targetSelect.value = preferredThumb;
            } else {
                targetSelect.selectedIndex = 0;
            }
        };

        if (select) {
            applySmartSelection(select);
            if (typeof onBatchCertChanged === 'function' && select.id === 'batchCertSelect') onBatchCertChanged();
        }

        if (batchCertSelect && !customTargetId) {
            applySmartSelection(batchCertSelect);
            if (typeof onBatchCertChanged === 'function') onBatchCertChanged();
        }

        // Auto-select match for active seller in seller settings modal
        if (sellerCertSelect && !customTargetId) {
            const certInput = document.getElementById('seller_cert_path');
            const targetThumb = certInput ? certInput.value.trim().toUpperCase() : '';
            if (targetThumb) {
                const match = Array.from(sellerCertSelect.options).find(o => o.value && o.value.toUpperCase() === targetThumb);
                if (match) {
                    sellerCertSelect.value = match.value;
                }
            } else if (preferredThumb) {
                sellerCertSelect.value = preferredThumb;
            }
            if (typeof onSellerCertChanged === 'function') onSellerCertChanged();
        }

        if (userTriggered) {
            showToast('КриптоПро', `Обновлено! Доступно сертификатов: ${certs.length} (действующих: ${validCount})`, validCount > 0 ? 'success' : 'warning');
        }
    } catch (err) {
        console.error("populateCertificatesDropdown error:", err);
        updatePluginBadges('error', '❌ Ошибка плагина');
        const errText = String(err.message || 'Плагин не отвечает').replace(/[<>&"]/g, ch => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;' }[ch]));
        updateOptions(`<option value="">-- Ошибка: ${errText} --</option>`);
        if (userTriggered) {
            showToast('Ошибка КриптоПро', err.message || 'Не удалось связаться с плагином', 'error');
        }
    }
}

/**
 * Sign base64 data using CryptoPro (detached signature)
 */
async function signDataWithCryptoPro(base64Data, thumbprint) {
    let targetThumb = thumbprint;

    // If no thumbprint passed, pick from UI or first available
    if (!targetThumb) {
        const uiCertSelect = document.getElementById('seller_cert_select') || document.getElementById('batchCertSelect');
        targetThumb = uiCertSelect ? uiCertSelect.value : null;
    }

    if (!targetThumb && cryptoProCerts.length > 0) {
        const firstValid = cryptoProCerts.find(c => !c.isExpired);
        targetThumb = firstValid ? firstValid.thumbprint : cryptoProCerts[0].thumbprint;
    }

    if (!targetThumb) {
        await loadCryptoProCerts();
        if (cryptoProCerts.length > 0) {
            const firstValid = cryptoProCerts.find(c => !c.isExpired);
            targetThumb = firstValid ? firstValid.thumbprint : cryptoProCerts[0].thumbprint;
        }
    }

    if (!targetThumb) {
        throw new Error("Не выбран сертификат УКЭП для подписания");
    }

    // Safety pre-check: prevent 0x800B0101 by rejecting expired certificate early with clear message
    const certMeta = (cryptoProCerts || []).find(c => c.thumbprint && c.thumbprint.toUpperCase() === targetThumb.toUpperCase());
    if (certMeta && certMeta.isExpired) {
        const expStr = certMeta.validTo ? new Date(certMeta.validTo).toLocaleDateString('ru-RU') : 'ранее';
        throw new Error(`Срок действия сертификата «${certMeta.subject}» истёк (${expStr}). КриптоПро блокирует подписание (ошибка 0x800B0101). Выберите действующую ЭЦП.`);
    }

    // Direct CAdES plugin
    if (window.cadesplugin) {
        const { cert, store } = await findCadesCertificate(targetThumb);
        try {
            const oSigner = await window.cadesplugin.CreateObjectAsync("CAdESCOM.CPSigner");
            await oSigner.propset_Certificate(cert);
            await oSigner.propset_CheckCertificate(false);

            const oSignedData = await window.cadesplugin.CreateObjectAsync("CAdESCOM.CadesSignedData");
            await oSignedData.propset_ContentEncoding(window.cadesplugin.CADESCOM_BASE64_TO_BINARY);
            await oSignedData.propset_Content(base64Data);

            return await oSignedData.SignCades(oSigner, window.cadesplugin.CADESCOM_CADES_BES, true);
        } finally {
            await closeCadesStore(store);
        }
    }

    throw new Error("Плагин КриптоПро недоступен для создания подписи");
}

let isSilentCzRefreshRunning = false;
let lastSilentCzCheckTimestamp = 0;

/**
 * Бесшовное авто-продление токена Честного Знака в фоновом режиме через плагин КриптоПро.
 */
async function silentCheckAndRefreshCzToken() {
    const now = Date.now();
    if (isSilentCzRefreshRunning || (now - lastSilentCzCheckTimestamp < 3 * 60 * 1000)) {
        return;
    }
    if (!currentSellerId) {
        return;
    }

    try {
        isSilentCzRefreshRunning = true;
        lastSilentCzCheckTimestamp = now;

        const status = await apiFetch(`/sellers/${currentSellerId}/cz-token-status`);
        if (!status || !status.needs_refresh || !status.cz_inn) {
            return;
        }

        console.log(`[Auto-Refresh CZ] Seller ${currentSellerId} token needs refresh (age: ${status.age_seconds || 'n/a'}s). Silently requesting challenge...`);

        // 1. Получаем challenge
        const challenge = await apiFetch(`/sellers/${currentSellerId}/cz-challenge`);
        if (!challenge || !challenge.uuid || !challenge.data) {
            return;
        }

        // 2. Находим thumbprint
        let targetThumb = status.thumbprint;
        if (!targetThumb || !cryptoProCerts.some(c => c.thumbprint.toLowerCase() === targetThumb.toLowerCase())) {
            await loadCryptoProCerts();
            const matchByInn = cryptoProCerts.find(c => c.inn && c.inn === status.cz_inn);
            if (matchByInn) {
                targetThumb = matchByInn.thumbprint;
            } else if (cryptoProCerts.length > 0) {
                targetThumb = cryptoProCerts[0].thumbprint;
            }
        }

        if (!targetThumb) {
            return;
        }

        // 3. Создаем присоединенную подпись
        let signature = null;
        if (window.cryptoPro && typeof window.cryptoPro.createAttachedSignature === 'function') {
            try {
                signature = await window.cryptoPro.createAttachedSignature(targetThumb, challenge.data);
            } catch (e) {
                console.debug("cryptoPro.createAttachedSignature fallback:", e);
            }
        }

        if (!signature && window.cadesplugin) {
            signature = await signAttachedWithCades(targetThumb, challenge.data);
        }

        if (!signature) return;

        // 4. Отправляем на сервер
        const signinRes = await apiFetch(`/sellers/${currentSellerId}/cz-signin`, {
            method: 'POST',
            body: JSON.stringify({
                uuid: challenge.uuid,
                data: signature
            })
        });

        console.log(`[Auto-Refresh CZ] ✅ Token for seller ${currentSellerId} refreshed silently:`, signinRes.token_preview || 'OK');

        const czStatusEl = document.getElementById('seller_cz_token_status');
        if (czStatusEl) {
            czStatusEl.innerHTML = `<span style="color:var(--status-delivered); font-weight:600;">✅ Токен активен в БД (${signinRes.token_preview || 'обновлен в фоне'})</span>`;
        }
    } catch (e) {
        console.debug("[Auto-Refresh CZ] Silent refresh note:", e.message || e);
    } finally {
        isSilentCzRefreshRunning = false;
    }
}

let _activeCzRefreshPromise = null;

/**
 * Принудительное обновление динамического токена Честного Знака через браузерный плагин КриптоПро.
 * Вызывается при нажатии «Актуализировать ЧЗ», при 401 ошибке от True API или превентивно перед отправкой.
 * Защищен от параллельных гонок (Promise-мьютекс).
 * @param {string} sellerId - UUID продавца
 * @returns {Promise<boolean>} True если токен успешно получен и сохранен в БД
 */
async function forceRefreshCzTokenViaBrowser(sellerId) {
    const targetSellerId = sellerId || currentSellerId;
    if (!targetSellerId) {
        console.warn("[Force-Refresh CZ] sellerId is missing");
        return false;
    }

    if (_activeCzRefreshPromise) {
        console.log("[Force-Refresh CZ] Re-authentication already in progress, awaiting shared promise...");
        return await _activeCzRefreshPromise;
    }

    _activeCzRefreshPromise = (async () => {
        try {
            console.log(`[Force-Refresh CZ] Requesting auth challenge for seller ${targetSellerId}...`);
            const challenge = await apiFetch(`/sellers/${targetSellerId}/cz-challenge`);
            if (!challenge || !challenge.uuid || !challenge.data) {
                throw new Error("Не удалось получить строку challenge от Честного Знака");
            }

            // Get seller info
            let seller = (typeof currentSeller !== 'undefined' && currentSeller && currentSeller.id === targetSellerId)
                ? currentSeller
                : null;
            if (!seller) {
                try {
                    seller = await apiFetch(`/sellers/${targetSellerId}`);
                } catch (e) {
                    console.debug("[Force-Refresh CZ] Could not fetch seller object:", e);
                }
            }

            const sellerInn = seller ? (seller.cz_inn || '') : '';
            let targetThumb = seller ? (seller.cryptopro_cert_thumbprint || seller.cz_cert_path || '') : '';

            await loadCryptoProCerts();
            if (!targetThumb || !cryptoProCerts.some(c => c.thumbprint.toLowerCase() === targetThumb.toLowerCase())) {
                const matchByInn = sellerInn ? cryptoProCerts.find(c => c.inn && c.inn === sellerInn) : null;
                if (matchByInn) {
                    targetThumb = matchByInn.thumbprint;
                } else if (cryptoProCerts.length > 0) {
                    targetThumb = cryptoProCerts[0].thumbprint;
                }
            }

            if (!targetThumb) {
                throw new Error("Не найден подходящий сертификат УКЭП в хранилище КриптоПро");
            }

            let signature = null;
            if (window.cryptoPro && typeof window.cryptoPro.createAttachedSignature === 'function') {
                try {
                    signature = await window.cryptoPro.createAttachedSignature(targetThumb, challenge.data);
                } catch (e) {
                    console.debug("cryptoPro.createAttachedSignature fallback:", e);
                }
            }

            if (!signature && window.cadesplugin) {
                signature = await signAttachedWithCades(targetThumb, challenge.data);
            }

            if (!signature) {
                throw new Error("Не удалось сформировать присоединенную подпись УКЭП через плагин КриптоПро");
            }

            const signinRes = await apiFetch(`/sellers/${targetSellerId}/cz-signin`, {
                method: 'POST',
                body: JSON.stringify({
                    uuid: challenge.uuid,
                    data: signature
                })
            });

            console.log(`[Force-Refresh CZ] ✅ Token refreshed successfully:`, signinRes.token_preview || 'OK');
            lastSilentCzCheckTimestamp = Date.now();

            const czStatusEl = document.getElementById('seller_cz_token_status');
            if (czStatusEl) {
                czStatusEl.innerHTML = `<span style="color:var(--status-delivered); font-weight:600;">✅ Токен активен в БД (${signinRes.token_preview || 'обновлен через ЭЦП'})</span>`;
            }
            return true;
        } catch (err) {
            console.warn(`[Force-Refresh CZ] Re-authentication failed:`, err);
            return false;
        } finally {
            _activeCzRefreshPromise = null;
        }
    })();

    return await _activeCzRefreshPromise;
}

// Global window bindings
window.initCryptoProPlugin = initCryptoProPlugin;
window.checkPluginLoaded = checkPluginLoaded;
window.loadCryptoProCerts = loadCryptoProCerts;
window.findCadesCertificate = findCadesCertificate;
window.signAttachedWithCades = signAttachedWithCades;
window.populateCertificatesDropdown = populateCertificatesDropdown;
window.signDataWithCryptoPro = signDataWithCryptoPro;
window.signBase64WithCades = signDataWithCryptoPro;
window.silentCheckAndRefreshCzToken = silentCheckAndRefreshCzToken;
window.forceRefreshCzTokenViaBrowser = forceRefreshCzTokenViaBrowser;


