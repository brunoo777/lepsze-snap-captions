# Lepsze Snap Captions

Skrypt do DaVinci Resolve, który zamienia ścieżkę napisów w animowane tytuły Text+. Każde słowo wchodzi wtedy, gdy pada w nagraniu, a nie ze stałym opóźnieniem.

- **Tekst i podział na linijki** bierze ze ścieżki napisów w Resolve.
- **Czas każdego słowa** wyznacza z dźwięku na osi, lokalnie, za pomocą Whispera.
- **Wygląd i animację** kopiuje z wybranego tytułu Text+, który leży na osi.

## Wymagania

- macOS i DaVinci Resolve Studio (sprawdzone na wersji 21.2)
- Python 3
- `ffmpeg` i `whisper-cli`:

```bash
brew install ffmpeg whisper-cpp
```

- model Whisper w folderze `~/models`, np. `ggml-large-v3-turbo.bin` z <https://huggingface.co/ggerganov/whisper.cpp>

## Instalacja

```bash
cp "Lepsze Snap Captions.py" "$HOME/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility/"
```

## Użycie

1. Zrób transkrypcję w Resolve, tak żeby na osi była ścieżka napisów.
2. Połóż na osi tytuł Text+ z animacją w modyfikatorze Follower. To wzór stylu.
3. Wybierz **Workspace > Scripts > Lepsze Snap Captions**.
4. Wskaż napisy, ścieżkę z głosem i styl, potem kliknij **Generuj napisy**.

Tytuły trafiają na najniższą pustą ścieżkę wideo, nad którą nic nie leży. Jeśli takiej nie ma, skrypt dodaje nową. Skrypt nie zmienia innych klipów, tylko wyłącza widoczność ścieżki napisów, żeby tekst się nie dublował.

**Wyprzedzenie** mówi, o ile klatek wcześniej startuje animacja, żeby słowo było już widoczne w chwili, gdy pada. Jeśli słowa wydają się spóźnione, zwiększ tę liczbę.

## Jak to działa

Follower ma jeden wspólny Delay liczony na znak. Skrypt ustawia go na bardzo dużą wartość, więc każde słowo czyta krzywe animacji z własnego odcinka czasu. W każdym odcinku leży kopia oryginalnej animacji, przesunięta na moment wejścia tego słowa.

## Ograniczenia

- Klipy audio ze zmienioną prędkością i compound clipy trzeba najpierw wyrenderować do pliku.
- Skrypt czyta pierwszą ścieżkę audio każdego pliku.
- Głośna muzyka na ścieżce z głosem pogarsza dokładność.
- Przy zlanych słowach początek może się różnić o kilka klatek.

## Testy

Nie wymagają uruchomionego Resolve:

```bash
python3 -m unittest discover tests -v
```
