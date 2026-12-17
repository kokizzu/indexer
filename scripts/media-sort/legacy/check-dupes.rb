
dupDirs = {}
dupFiles = {}
validExts = {'mp4' => true, 'mkv' => true, 'wmv' => true, 'mpg' => true}
Dir.glob('**/*').each do |fname|
    if File.directory? fname
        dir = fname.delete('^a-zA-Z').downcase
        next if dir == ''
        next if dir.end_with? 'subs'
        unless dupDirs[dir].nil?
            puts "possibleDupDir: #{fname}"
            puts "possibleDupDir: #{dupDirs[dir]}"
        end
        dupDirs[dir] = fname
    else
        size = File.size fname
        puts "largeFile: #{size/1024/1024} #{fname}" if size > 2_000_000_000
        dir = File.dirname fname
        ext = File.extname(fname).downcase
        if fname == 'RARBG_DO_NOT_MIRROR.exe' or
            fname == 'WWW.YTS.RE.jpg' or
            fname == 'www.YTS.AM.jpg'
            File.delete fname
        end
        if ext == '.srt'
            f = fname.downcase[0..-5]
            if f.end_with? 'german' or 
                f.end_with? 'italian' or 
                f.end_with? 'portuguese' or 
                f.end_with? 'polish' or 
                f.end_with? 'turkish' or 
                f.end_with? 'swedish' or 
                f.end_with? 'nor' or 
                f.end_with? 'russian' or 
                f.end_with? 'hungarian' or 
                f.end_with? 'arabic' or 
                f.end_with? 'tam' or 
                f.end_with? 'hin' or 
                f.end_with? 'tgl' or 
                f.end_with? 'bokmal' or 
                f.end_with? 'may' or 
                f.end_with? 'und' or 
                f.end_with? 'dutch' or 
                f.end_with? 'french' or 
                f.end_with? 'slo' or 
                f.end_with? 'fil' or 
                f.end_with? 'ukr' or 
                f.end_with? 'lithuanian' or 
                f.end_with? 'czech' or 
                f.end_with? 'estonian' or 
                f.end_with? 'latvian' or 
                f.end_with? 'bulgarian' or 
                f.end_with? 'slovenian' or 
                f.end_with? 'chinese' or 
                f.end_with? 'thai' or 
                f.end_with? 'korean' or 
                f.end_with? 'hrv' or 
                f.end_with? 'tel' or 
                f.end_with? 'hebrew' or 
                f.end_with? 'japanese' or 
                f.end_with? 'spanish' or 
                f.end_with? 'finnish' or 
                f.end_with? 'danish' or 
                f.end_with? 'greek' or 
                f.end_with? 'vietnamese' or 
                f.end_with? 'romanian' 
                File.delete fname
            # elsif !f.end_with? 'english'
                # puts "toAddSub #{fname}"
            end
        end

        next unless validExts[ext]
        unless dupFiles[dir].nil?
            puts "possibleDupFile: #{fname}"
        end
        dupFiles[dir] = ext
    end
end